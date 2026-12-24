"""Worktree teardown assessment (S4): would tearing these down lose work git cannot get back?

teardown_plan reads the command line and hands over what it would tear down: worktree
directories (`git worktree remove`, a recursive `rm`) and refs (`git branch -d/-D`,
`git update-ref -d`), each with the directory it runs in. This module asks git,
read-only, whether any of that is the only copy of some work.

Design: docs/worktree-teardown-guard-design.md.

Entry point:
  assess(look, teardowns, deletions, ...) -> advisories; raises RefusedError when work would be lost
"""

from __future__ import annotations

import codecs
import os
import re
import shlex
import stat
import time
import unicodedata
from collections.abc import Iterator
from typing import NamedTuple

from aiteam.services.tool_guard.look import DID_NOT_RUN, Look
from aiteam.services.tool_guard.verdicts import Host, Limit, Refusal, RefusedError

# ── S4 criterion: git reachability, NOT "did this land on the default branch" ──
#
# 2026-08-14 rework (user-authorized, both defects measured end-to-end first).
# The question this guard actually has to answer is "if this teardown happens,
# does any commit become unreachable?", and git answers exactly that question
# exactly. The previous criterion asked "is this merged into master?" instead,
# and got two things wrong:
#
#   (1) Wrong target. `git worktree remove` does not delete branches. Measured
#       on a throwaway repo: after removing a worktree whose HEAD was attached,
#       the branch ref was still there and
#       `git rev-list <sha> --not --branches --remotes --tags` printed nothing.
#       Only a DETACHED worktree can orphan commits on removal. So hard-blocking
#       committed work on an attached branch protected nothing while blocking
#       routine cleanup.
#   (2) Wrong baseline. `origin/HEAD` -> master/main is not where development
#       lives in every repo. Measured on a real work repo where development sits
#       on a long-lived feature branch ~1090 commits ahead of master: a chore
#       branch cut from that parent shows 810 "not equivalent" commits against
#       master and 0 against its actual parent - an 810x false positive that
#       hard-blocked a legitimate cleanup.
#
# The old helpers (_main_branch_name / _cherry_lines / _all_commits_patch_equivalent
# / _cherry_breakdown) were deleted with this change, deliberately: patch-id
# equivalence against a guessed base branch is a proxy for reachability, and the
# proxy is what broke. Do not reintroduce them here.
#
# ASYMMETRY (the rule every branch below obeys): a false ALLOW loses work
# silently and irreversibly; a false BLOCK costs one human `--force` after
# reading the message. So every "cannot determine" path - git missing, timeout,
# for-each-ref empty, rev-list failing, HEAD state unreadable, a teardown target
# the tokenizer cannot pin down - resolves to BLOCK, never to ALLOW. The single
# exception is "this path has nothing to do with git at all" (no .git present
# and git says it is not a working tree), where there is no committed or
# uncommitted git state to lose.
#
# 2026-08-14 adversarial-review round 2 closed the places where that rule was
# only claimed. Each was reproduced on a real repo before being changed:
#   - `git status` failing was read as "nothing to say", so a pruned/corrupt
#     worktree full of uncommitted work was handed to `rm -rf` (git errors, rm
#     does not). Now: an uninspectable directory that still carries .git blocks.
#   - "HEAD is attached, so the branch survives" is only true for a LINKED
#     worktree. A self-contained clone under .claude/worktrees/ keeps its refs
#     inside the directory being deleted, so the branch dies with it.
#   - `git branch -D a a-backup` let the two operands alibi each other: each
#     probe excluded only its own ref, so each found the other still reaching
#     the commits, and both were deleted. Exclusion is now the union of every
#     ref the whole command line destroys.
#   - Refname exclusion compared raw strings, so on a case-insensitive or
#     Unicode-normalizing filesystem the doomed ref failed to match its own
#     stored spelling, the exclusion silently did nothing, and the orphan set
#     came back empty for every branch. Comparison is now normalized (wide
#     exclusion errs toward blocking).
#   - Ignored-but-precious files (.env, data/, *.db) are not in
#     `git status --porcelain`, so "clean" worktrees whose only unique content
#     was ignored files were waved through. They are now weighed.
#
# Probe economy (task 8fd94cd7): the budget is a few seconds on a machine that
# may be fully loaded, so the probes that decide a block come first and are
# merged where git answers several questions at once. One rev-parse locates a
# worktree (inside? its git dir, its top level, its HEAD); one for-each-ref per
# repository serves every target in it; the refs a line deletes in one repository
# share one rev-list, and only a non-empty answer is attributed ref by ref. The
# "is this branch the only reference" note on an attached worktree decides
# nothing, so it runs last and only while budget is left.

_REACHABILITY_REF_NAMESPACES = ("refs/heads", "refs/remotes", "refs/tags")

# Enough hashes to make the message actionable without turning a block into a wall.
_ORPHAN_SAMPLE_LIMIT = 10

# Ignored paths that a teardown may destroy without losing anything: caches and
# build output that a command regenerates. Anything else that is ignored (.env,
# data/, *.db, local notes) is by definition tracked by nothing and pushed
# nowhere - git cannot get it back, so it weighs the same as uncommitted work.
_REGENERABLE_IGNORED_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".cache",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        "htmlcov",
        ".coverage",
        "coverage",
        ".next",
        ".turbo",
        ".parcel-cache",
        ".gradle",
        ".DS_Store",
        # Test tools' own output directories (ruling D2, task 8fd94cd7). Not
        # `screenshots`: as often a hand-made record as a test artifact.
        "test-results",
        "playwright-report",
        ".hypothesis",
    }
)
_REGENERABLE_IGNORED_SUFFIXES = (".pyc", ".pyo", ".egg-info", ".log", ".tmp")

# Enough names (status lines, ignored entries) to make a message actionable; the count carries the rest.
_SAMPLE_LIMIT = 5
# The attached-HEAD note probes only with at least this much budget left.
_ADVISORY_RESERVE_S = 1.0

UNSAVED, UNVERIFIED, TIMEOUT = "unsaved", "unverified", "timeout"
_PROBE_FAILED = "（探测失败/超时）"
_REACH_UNKNOWN = f"无法完成可达性探测{_PROBE_FAILED}，不能确认删除后 commit 仍可找回"
_GIT_UNAVAILABLE_REF = "git 探测无法完成（git 不可用/超时），无法确认删除后 commit 仍可找回"
_KEEP_ADVICE = "先提交/推送备份，或 git branch <名字> <commit> 给它一个引用；"
_MANUAL = "确认要放弃这些改动需本人手动处理，不要重放这条被拦的命令。"


def _norm_ref(name: str) -> str:
    """Fold a refname for comparison on filesystems that fold it for storage.

    macOS (APFS) matches refs case-insensitively and normalizes Unicode, so
    `git branch -D worktree-wf_case` really deletes `refs/heads/worktree-Wf_Case`
    while an exact string comparison fails to recognize the two as the same ref.
    That miss used to leave the doomed ref inside the exclusion list, which makes
    the orphan set empty for every branch - a blanket false allow. Folding wide
    can only over-exclude, i.e. over-block, which is the safe direction.
    """
    return unicodedata.normalize("NFC", name).casefold()


def _format_orphans(orphans: list[str]) -> str:
    listed = ", ".join(orphans[:_ORPHAN_SAMPLE_LIMIT])
    return listed + ("…" if len(orphans) >= _ORPHAN_SAMPLE_LIMIT else "")


def _sample(items: list[str], total: int | None = None) -> str:
    """The first few items, and how many there are when that is more."""
    total = len(items) if total is None else total
    more = f" 等 {total} 项" if total > _SAMPLE_LIMIT else ""
    return "、".join(items[:_SAMPLE_LIMIT]) + more


def _teardown_variant(reason: str) -> str:
    """unverified when the probe could not answer, unsaved when work would really be lost.

    Every "could not determine" reason in S4 says 无法 (cannot); every real-loss
    reason names what would be lost instead. The test pins each reason text.
    """
    return UNVERIFIED if "无法" in reason else UNSAVED


# ── What a worktree holds that no commit does (rulings D1-D3, task 8fd94cd7) ──
#
# Uncommitted and untracked changes always count. Ignored content counts unless it
# is regenerable: a built-in cache or build-output name, or a path the repository
# itself lists as regenerable in a tracked _MANIFEST file at its root (the committed
# copy in the target worktree and in the main checkout, both). The list covers
# ignored content only, never untracked or modified files, and an entry that would
# cover everything or climb out of the repository is refused. A symbolic link is
# no content in either state: removing the worktree removes the link, never what it
# points to (a target inside the worktree is weighed as an entry of its own). A
# directory git reports collapsed (`!! data/`, `?? new/`) is walked, up to
# _WALK_LIMIT entries, to see what it really holds; empty directories hold
# nothing, and neither do regular files whose data is 0 bytes, untracked or
# ignored (task a13520b9; extended attributes are not looked at, design §7.2). A
# tracked file emptied out is a change and still counts. Whatever goes with a
# teardown without counting is listed when it passes.

_MANIFEST = ".aiteam-regenerable"
_MANIFEST_MAX_BYTES = 64 * 1024
_WALK_LIMIT = 2000  # directory entries a walk reads before it stops counting
# One porcelain -z record. The runner strips its output, so the first record may
# have lost the leading space of its code (` M x` arrives as `M x`).
_STATUS_RE = re.compile(r"([ MTADRCU?!]{2}|[MTADRCU?!]) (.+)", re.S)


def _status_entries(out: str) -> list[tuple[str, str]]:
    """(two-letter code, path) for each record of `git status --porcelain -z`."""
    entries: list[tuple[str, str]] = []
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        record = _STATUS_RE.fullmatch(fields[i])
        i += 1
        if record is None:
            continue
        code = record.group(1).rjust(2)
        entries.append((code, record.group(2)))
        if "R" in code or "C" in code:
            i += 1  # the source path of a rename or copy follows as a record of its own
    return entries


class _Manifest(NamedTuple):
    exact: tuple[str, ...]  # repository-relative paths, each covering what lies beneath
    anywhere: tuple[tuple[str, ...], ...]  # `**/a/b`: the segments a/b at any depth
    refused: tuple[str, ...]


def _parse_manifest(texts: list[str]) -> _Manifest:
    exact: list[str] = []
    anywhere: list[tuple[str, ...]] = []
    refused: list[str] = []
    for text in texts:
        for line in text.splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            body = entry[3:] if entry.startswith("**/") else entry
            segments = body.rstrip("/").split("/")
            if entry.startswith("/") or any(ch in body for ch in "*?[") or \
                    any(seg in ("", ".", "..") for seg in segments):
                refused.append(entry)
            elif entry.startswith("**/"):
                anywhere.append(tuple(segments))
            else:
                exact.append("/".join(segments))
    return _Manifest(tuple(exact), tuple(anywhere), tuple(dict.fromkeys(refused)))


def _listed(rel: str, manifest: _Manifest) -> bool:
    segments = rel.strip("/").split("/")
    joined = "/".join(segments)
    if any(joined == entry or joined.startswith(entry + "/") for entry in manifest.exact):
        return True
    return any(segments[i : i + len(seq)] == list(seq)
               for seq in manifest.anywhere for i in range(len(segments) - len(seq) + 1))


def _builtin_regenerable(rel: str) -> bool:
    return any(p in _REGENERABLE_IGNORED_NAMES or p.endswith(_REGENERABLE_IGNORED_SUFFIXES)
               for p in rel.strip("/").split("/") if p)


_MANIFEST_REQUESTS = (f"HEAD:{_MANIFEST}", f"main-worktree/HEAD:{_MANIFEST}")
# A manifest saved with a byte order mark: the mark is file encoding, not part of the first entry.
_BOM = codecs.BOM_UTF8.decode("utf-8")
_BATCH_HEADER_RE = re.compile(r"[0-9a-f]{40,64} (\w+) \d+")


def _manifest_lines(out: str) -> list[str]:
    """The manifest lines in `git cat-file --batch` output, both copies as one list.

    Read line by line, never by the byte sizes in the headers: the runner decodes
    text, which turns CRLF into LF, so offsets drift into the next record. The two
    copies are a union anyway, so where one ends does not matter. Headers and
    `missing` records are left out, a BOM is dropped; anything but a blob, or more
    text than two manifests can hold, gives no lines at all (nothing counts as
    regenerable then).
    """
    if len(out) > 2 * _MANIFEST_MAX_BYTES:
        return []
    missing = {f"{request} missing" for request in _MANIFEST_REQUESTS}
    lines: list[str] = []
    for line in out.splitlines():
        header = _BATCH_HEADER_RE.fullmatch(line)
        if header is not None and header.group(1) != "blob":
            return []
        if header is None and line not in missing:
            lines.append(line.lstrip(_BOM))
    return lines


def _no_check(stage: str) -> None:
    """The budget check for a walk outside an assessment (tests, descriptions without a deadline)."""


def _link_note(root: str, rel: str, check=_no_check) -> str:
    check(f"读取软链 {rel}")
    try:
        return f"{rel} → {os.readlink(os.path.join(root, rel))}（软链，只删链接）"
    except OSError:
        return f"{rel}（软链，只删链接）"


def _size(n_bytes: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n_bytes >= scale:
            return f"{n_bytes / scale:.1f} {unit}"
    return f"{n_bytes} B"


class _TooManyEntriesError(Exception):
    """A walk reached _WALK_LIMIT entries."""


def _scan(path: str, enter, check=_no_check) -> Iterator[os.DirEntry]:
    """Every entry under `path`, each directory read lazily; a subdirectory is entered when `enter(entry)`.

    `check(stage)` runs before every directory is opened and every entry is read,
    so a slow mount answers to the judgement's one deadline. Raises
    _TooManyEntriesError at the entry past _WALK_LIMIT, having read no further;
    an unreadable directory raises OSError.
    """
    seen = 0
    stack = [path]
    while stack:
        current = stack.pop()
        check(f"读取目录 {current}")
        with os.scandir(current) as entries:
            iterator = iter(entries)
            while True:
                check(f"读取目录 {current}")
                entry = next(iterator, None)
                if entry is None:
                    break
                seen += 1
                if seen > _WALK_LIMIT:
                    raise _TooManyEntriesError
                yield entry
                if enter(entry):
                    stack.append(entry.path)


def _real_dir(entry: os.DirEntry) -> bool:
    return entry.is_dir(follow_symlinks=False)


def _tally(path: str, check=_no_check) -> tuple[int, int, bool]:
    """(regular files, their bytes, stopped at the limit) under `path`, symlinks not followed."""
    files = size = 0
    try:
        for entry in _scan(path, _real_dir, check):
            if not entry.is_symlink() and not _real_dir(entry):
                files += 1
                size += entry.stat(follow_symlinks=False).st_size
    except _TooManyEntriesError:
        return files, size, True
    except OSError:
        pass
    return files, size, False


def _describe(root: str, rel: str, check=_no_check) -> str:
    """One ignored entry for a message: a link and where it points, or how much it holds."""
    path = os.path.join(root, rel)
    check(f"检查 {rel}")
    if os.path.islink(path):
        return _link_note(root, rel, check)
    if os.path.isdir(path):
        files, size, cut = _tally(path, check)
        return f"{rel}/（{'超过 ' if cut else ''}{files} 个文件，{_size(size)}）"
    try:
        return f"{rel}（{_size(os.lstat(path).st_size)}）"
    except OSError:
        return rel


class _Content(NamedTuple):
    changed: list[str]  # uncommitted or untracked work, as status lines
    precious: list[str]  # ignored paths nothing can bring back
    kept: list[str]  # what goes with the teardown without counting, described
    refused: tuple[str, ...]  # manifest entries that were not applied


class _Holdings:
    """Sorts one worktree's status entries into work, unrecoverable content and the rest."""

    def __init__(self, root: str, manifest_loader, check=_no_check):
        self.root = root
        self._load = manifest_loader
        self.check = check
        self._manifest: _Manifest | None = None
        self.changed: list[str] = []
        self.precious: list[str] = []
        self.kept: list[str] = []

    def manifest(self) -> _Manifest:
        if self._manifest is None:
            self._manifest = self._load()
        return self._manifest

    def regenerable(self, rel: str) -> str:
        """"builtin", "listed", or "" for an ignored path."""
        if _builtin_regenerable(rel):
            return "builtin"
        return "listed" if _listed(rel, self.manifest()) else ""

    def _listed_note(self, rel: str) -> str:
        return _describe(self.root, rel, self.check) + f"（{_MANIFEST} 列为可再生）"

    def add(self, code: str, rel: str) -> None:
        name = rel.rstrip("/")
        self.check(f"检查 {rel}")
        if code not in ("??", "!!"):
            self.changed.append(f"{code.strip()} {rel}")
        elif os.path.islink(os.path.join(self.root, name)):
            self.kept.append(_link_note(self.root, name, self.check))
        elif code == "??":
            if self._unsaved(name, ignored=False):
                self.changed.append(f"?? {rel}")
        else:
            kind = self.regenerable(name)
            if kind == "listed":
                self.kept.append(self._listed_note(name))
            elif not kind:
                self.precious.extend(self._unsaved(name, ignored=True))

    def _unsaved(self, rel: str, ignored: bool) -> list[str]:
        """What counts under a new path: a directory's walk (_walk), a file unless it holds nothing (_empty)."""
        if os.path.isdir(os.path.join(self.root, rel)):
            return self._walk(rel, ignored)
        return [] if self._empty(rel) else [rel]

    def _empty(self, rel: str) -> bool:
        """A regular file of no bytes, kept with a note: whatever its name says, there is no work in it.
        Unreadable, it holds something. Extended attributes (a macOS resource fork) are not looked at:
        a residual risk of design §7.2."""
        path = os.path.join(self.root, rel)
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size:
                return False
        except OSError:
            return False
        self.kept.append(f"{rel}（空文件）")
        return True

    def _walk(self, rel: str, ignored: bool) -> list[str]:
        """What counts under a collapsed directory: itself when everything in it does, else its files.

        Links and files holding nothing (_empty) are kept, listed or built-in
        regenerable entries skipped (ignored content only), empty directories hold
        nothing. Past _WALK_LIMIT entries, or unreadable, the directory counts whole.
        """
        counted: list[str] = []
        skipped = False

        def enter(entry: os.DirEntry) -> bool:
            return _real_dir(entry) and not entry.is_symlink() and not kinds.get(entry.path)

        kinds: dict[str, str] = {}
        prefix = self.root.rstrip(os.sep) + os.sep
        try:
            for entry in _scan(os.path.join(self.root, rel), enter, self.check):
                child = entry.path[len(prefix):].replace(os.sep, "/")
                kind = kinds[entry.path] = self.regenerable(child) if ignored else ""
                if entry.is_symlink():
                    self.kept.append(_link_note(self.root, child, self.check))
                    skipped = True
                elif kind:
                    if kind == "listed":
                        self.kept.append(self._listed_note(child))
                    skipped = True
                elif _real_dir(entry):
                    continue
                elif self._empty(child):
                    skipped = True
                else:
                    counted.append(child)
        except (_TooManyEntriesError, OSError):
            return [rel]
        return sorted(counted) if skipped else ([rel] if counted else [])

    def content(self, entries: list[tuple[str, str]]) -> _Content:
        for code, rel in entries:
            self.add(code, rel)
        self.kept.sort()
        refused = self._manifest.refused if self._manifest is not None else ()
        return _Content(self.changed, self.precious, self.kept, refused)


def _path_is_inside(child: str, parent: str) -> bool:
    """True when `child` is `parent` or lives under it (symlinks resolved)."""
    try:
        c = os.path.realpath(child)
        p = os.path.realpath(parent)
        return c == p or c.startswith(p.rstrip(os.sep) + os.sep)
    except Exception:
        return True  # cannot tell -> treat as "refs die with the directory"


class Deletion(NamedTuple):
    """A ref the command line deletes, as teardown_plan plans it."""

    cwd: str  # the directory the deletion runs in
    ref: str  # the doomed full refname
    verb: str  # how a message names it: 删除分支, 强删分支, 删除远端跟踪分支, 删除引用
    plain: bool  # a local `-d` git's own merge check settles while HEAD is attached

    @property
    def name(self) -> str:
        return self.ref.split("/", 2)[-1]


_TIMEOUT_MANUAL = "请本人在终端用 git status / git log 确认没有会丢的改动后手动操作，不要重放这条被拦的命令。"


def _timeout_head(host: Host, limit: Limit) -> str:
    return (
        "[OS BLOCK] 拒绝本次 worktree/分支拆除：安全评估超时——本 hook 必须在 "
        f"{host.name} 的 {limit.host_s:g} 秒上限内答复，{limit.answer_s:.1f} 秒预算内没评估完，已按拦截处理。"
    )


def _because(why: str) -> str:
    """What made the line a teardown, for a timeout message ("" when nothing was said)."""
    return f"判为拆除的依据：{why}。" if why else ""


def out_of_time(stage: str, why: str) -> RefusedError:
    """The refusal of a teardown whose judgement never answered: it sat in one step (`stage`) past the limit."""
    return refuse(f"[OS BLOCK] 拒绝本次 worktree/分支拆除：安全评估超时（卡在：{stage}），已按拦截处理。"
                  f"请本人在终端确认后手动操作，不要重放这条被拦的命令。{_because(why)}", _object_of(stage), TIMEOUT)


def planning_timeout(host: Host, limit: Limit, stage: str, why: str) -> RefusedError:
    """The refusal when the deadline passes while the command line is still being read."""
    return refuse(f"{_timeout_head(host, limit)}读命令行、核对目录时就用完了预算（命令太长或磁盘太慢）。"
                  f"{_TIMEOUT_MANUAL}（卡在：{stage}）{_because(why)}", _object_of(stage), TIMEOUT)


def _object_of(stage: str) -> str:
    """What a step was about, for the user's line ("列出目录 <path>" -> the path)."""
    return stage.split(" ", 1)[-1][-32:]


def refuse(message: str, target: str, variant: str) -> RefusedError:
    """The refusal of a teardown: raised where it is reached, so nothing after it is probed."""
    return RefusedError(Refusal(message, "blocked_teardown", {"target": target}, variant))


class _Where(NamedTuple):
    """Where a worktree's git state lives, from one rev-parse."""

    common: str  # absolute git common dir
    toplevel: str  # the working tree's root
    head: str  # refs/heads/<branch> when attached, "HEAD" when detached


_NOT_GIT = _Where("", "", "")  # a directory git knows nothing about
_LOCATE = ["rev-parse", "--is-inside-work-tree", "--path-format=absolute", "--git-common-dir",
           "--show-toplevel", "--symbolic-full-name", "HEAD"]


def _paste_line(host: Host, command: str) -> str:
    return f"本人确认要放弃时，可在自己的终端执行（{host.model} 不要执行）：{command}"


def _git_prefix(where: _Where, fallback: str) -> str:
    """`git -C <checkout>` (or `--git-dir=` for a bare repository) to run a command against `where`."""
    if where.common and os.path.basename(where.common) == ".git":
        return f"git -C {shlex.quote(os.path.dirname(where.common))}"
    if where.common:
        return f"git --git-dir={shlex.quote(where.common)}"
    return f"git -C {shlex.quote(fallback)}"


def _ref_paste(host: Host, cwd: str, ref: str, verb: str) -> str:
    name = ref.split("/", 2)[-1]
    if verb == "删除引用":
        return _paste_line(host, f"git -C {shlex.quote(cwd)} update-ref -d {shlex.quote(ref)}")
    remote = " -r" if ref.startswith("refs/remotes/") else ""
    return _paste_line(host, f"git -C {shlex.quote(cwd)} branch -D{remote} {shlex.quote(name)}")


def _suffix_hits(paths: list[str], suffix: str, fold: bool) -> list[str]:
    """Worktree paths ending in `suffix` at a directory boundary (git's find_worktree_by_suffix)."""
    if not suffix:
        return []
    want = suffix.casefold() if fold else suffix
    hits = []
    for path in paths:
        start = len(path) - len(suffix)
        tail = path[start:].casefold() if fold else path[start:]
        if (start == 0 or (start > 0 and path[start - 1] in "/\\")) and tail == want:
            hits.append(path)
    return hits


# A worktree operand that is a plain path: one git and this guard read alike. Resolved
# to nothing, git finds nothing either (same suffix and path rules), and removes nothing.
_PLAIN_OPERAND_RE = re.compile(r"[^\s<>|&;$`'\"()\\*?\[\]{}~]+")


def _worktrees_named(paths: list[str], operand: str, path: str, check=_no_check) -> list[str]:
    """Every worktree `git worktree remove <operand>` may take, read as git reads it.

    git tries the operand as a path suffix unique among the repository's worktrees
    first, then as a path from where it runs (git-worktree(1), <worktree>). Both
    readings count, with and without case folding (core.ignorecase): assessing one
    worktree too many can only block.
    """
    found = [hit for fold in (False, True) for hit in [_suffix_hits(paths, operand, fold)] if len(hit) == 1]
    check(f"解析 worktree 路径 {operand}")
    real = os.path.realpath(path).casefold()
    same = []
    for listed in paths:
        check(f"解析 worktree 路径 {listed}")
        if os.path.realpath(listed).casefold() == real:
            same.append(listed)
    return list(dict.fromkeys([hits[0] for hits in found] + same))


class Assessment:
    """One command line's teardown targets, judged through the caller's Look."""

    def __init__(self, look: Look, host: Host, limit: Limit, why: str = ""):
        self.look, self.host, self.limit = look, host, limit
        self.why = why  # what made the line a teardown, for the timeout message
        self.n_targets = 0
        self.steps: list[tuple[str, float, int]] = []  # (probe, seconds, code), for the timeout message
        self.stage = ""  # what the assessment was doing last, for the timeout message
        self._ref_lists: dict[str, list[str] | None] = {}  # repository key -> every refname in it
        self.kept_notes: list[str] = []  # what passing teardowns take along without it counting
        self._worktree_lists: dict[str, list[str] | None] = {}  # realpath(cwd) -> the repository's worktrees

    # ── probes and the deadline ─────────────────────────────────────────────

    def git(self, step: str, args: list[str], cwd: str, timeout: float = 5.0,
            stdin_text: str | None = None) -> tuple[int, str]:
        self.stage = f"git {step}（{cwd}）"
        started = time.monotonic()
        code, out = self.look.git(args, cwd, timeout=timeout, stdin_text=stdin_text)
        self.steps.append((step, time.monotonic() - started, code))
        return code, out

    def check_deadline(self, target: str = "") -> None:
        """S4 ran out of its time: block instead of answering after the host has given up.

        A host that gets no answer in time runs the tool unassessed, which is exactly
        the silent false ALLOW the asymmetry rule above forbids. Reaching the deadline
        is "cannot determine", so it blocks.

        `n_targets` is how many distinct worktrees/refs the command tears down. With
        only one, splitting the command cannot help - git itself is too slow to be
        assessed in time - so the way out is a manual check, not a retry. The
        message says what the machine was doing: its load and every probe's time.
        """
        remaining = self.look.remaining()
        if remaining is None or remaining > 0:
            return
        head = _timeout_head(self.host, self.limit)
        if self.n_targets <= 1:
            message = f"{head}这条命令只拆一个目标仍然超时，git 或磁盘本身太慢，分批也过不去。{_TIMEOUT_MANUAL}"
        else:
            message = (
                f"{head}一条命令里要检查的 worktree/分支太多，或 git、磁盘响应太慢。"
                "请分批拆除：每条命令只带一两个 worktree 或分支，逐批重试；"
                f"若只带一个仍超时，说明 git 或磁盘本身太慢，{_TIMEOUT_MANUAL}"
            )
        raise refuse(f"{message}{self._timing(target)}{_because(self.why)}", target or "worktree", TIMEOUT)

    def at(self, stage: str, target: str = "") -> None:
        """Note what the assessment is doing (for a timeout message), then check the deadline."""
        self.stage = stage
        self.look.note(stage)
        self.check_deadline(target)

    def _timing(self, target: str) -> str:
        """Load, cores, each probe's time and the one the deadline cut, for a timeout message."""
        parts = []
        try:
            load = os.getloadavg()
            cores = os.cpu_count() or 0
            busy = "，负载高于核数，git 子进程排不上 CPU，稍后负载降下来再试" if cores and load[0] > cores else ""
            parts.append(f"整机负载 {load[0]:.1f}/{load[1]:.1f}/{load[2]:.1f}（1/5/15 分钟，{cores} 核）{busy}")
        except (AttributeError, OSError):
            pass
        done = [f"{step} {secs:.2f}s" for step, secs, code in self.steps if code != DID_NOT_RUN]
        cut = [step for step, _secs, code in self.steps if code == DID_NOT_RUN]
        parts.append(f"已完成的探测：{'、'.join(done) or '无'}")
        if cut:
            parts.append(f"被截止时间打断的探测：{cut[-1]}")
        if target:
            parts.append(f"超时时正在评估：{target}")
        parts.append(f"卡在：{cut[-1] if cut else self.stage or '开始评估之前'}")
        return "（" + "；".join(parts) + "）"

    # ── refs ────────────────────────────────────────────────────────────────

    def _all_refs(self, key: str, cwd: str) -> list[str] | None:
        """Every refname of the repository at `cwd`, once per repository (`key`); None when unreadable."""
        if key not in self._ref_lists:
            code, out = self.git("for-each-ref", ["for-each-ref", "--format=%(refname)"], cwd, timeout=8.0)
            self._ref_lists[key] = [ln.strip() for ln in out.splitlines() if ln.strip()] if code == 0 else None
        return self._ref_lists[key]

    def _unreached(self, cwd: str, revs: list[str], keep: list[str]) -> tuple[bool, list[str]]:
        """(determined, commits reachable from `revs` but from none of `keep`)."""
        # One rev per line on stdin, exclusions prefixed with '^'; argv would overflow
        # on a repo with hundreds of remote branches and tags.
        stdin_text = "\n".join(revs + [f"^{ref}" for ref in keep]) + "\n"
        rc, out = self.git(
            "rev-list",
            ["rev-list", "--stdin", f"--max-count={_ORPHAN_SAMPLE_LIMIT}", "--abbrev-commit"],
            cwd, timeout=8.0, stdin_text=stdin_text,
        )
        if rc != 0:
            return False, []
        return True, [ln.strip() for ln in out.splitlines() if ln.strip()]

    def orphan_commits(
        self,
        path: str,
        rev: str,
        exclude_refs: tuple[str, ...] = (),
        namespaces: tuple[str, ...] = _REACHABILITY_REF_NAMESPACES,
        repo_key: str = "",
    ) -> tuple[bool, list[str]]:
        """Commits reachable from `rev` but from no other ref. Returns (determined, shas).

        `determined` is False when the probe could not be completed (git failure,
        timeout, no refs at all) - callers must treat that as "block", never as
        "nothing found". `exclude_refs` holds full refnames (refs/heads/<branch>)
        that are about to disappear, e.g. every branch a `git branch -D` line would
        delete; they are filtered out in Python instead of relying on git's own
        `--not --branches`, which would include the doomed refs themselves and make
        the orphan set come back empty for EVERY branch - a blanket false allow.

        `namespaces` narrows what counts as surviving evidence. The default is every
        local ref; a directory that carries its own git dir passes ("refs/remotes",)
        instead, because its local refs are inside what is about to be deleted.
        `repo_key` names the repository, so one ref listing serves all its targets.
        """
        refs = self._all_refs(repo_key or os.path.realpath(path), path)
        prefixes = tuple(ns + "/" for ns in namespaces)
        listed = [ref for ref in refs or () if ref.startswith(prefixes)]
        if not listed:
            return False, []  # no refs at all to weigh against: undetermined, not "nothing found"
        excluded = {_norm_ref(ref) for ref in exclude_refs}
        keep = [ref for ref in listed if _norm_ref(ref) not in excluded]
        return self._unreached(path, [rev], keep)

    # ── worktrees ───────────────────────────────────────────────────────────

    def _where(self, path: str) -> tuple[_Where | None, str | None]:
        """Where `path`'s git state lives: (_Where, None), (_NOT_GIT, None) or (None, why it cannot be read)."""
        code, out = self.git("rev-parse", _LOCATE, path)
        if code == DID_NOT_RUN:
            return None, "git 探测无法完成（git 不可用/超时），无法确认该目录里没有未提交工作"
        lines = out.splitlines()
        if code == 0 and len(lines) == 4 and lines[0] == "true" and all(lines):
            return _Where(lines[1], lines[2], lines[3]), None
        return self._where_step_by_step(path)

    def _where_step_by_step(self, path: str) -> tuple[_Where | None, str | None]:
        """The merged probe failed: not a working tree, an unborn HEAD, or git older than 2.31."""
        inside_code, inside = self.git("rev-parse --is-inside-work-tree", ["rev-parse", "--is-inside-work-tree"], path)
        if inside_code == DID_NOT_RUN:
            return None, "git 探测无法完成（git 不可用/超时），无法确认该目录里没有未提交工作"
        if inside_code != 0 or inside != "true":
            if os.path.exists(os.path.join(path, ".git")):
                # A worktree whose admin entry was pruned, or a damaged repo: git
                # refuses to look, but the files - including never-committed ones -
                # are still on disk and `rm -rf` will not complain about any of this.
                return None, (
                    "该目录带有 .git 但 git 无法检查它（worktree 已被 prune / 管理目录损坏 / 权限问题），"
                    "无法确认里面没有未提交内容"
                )
            return _NOT_GIT, None
        common_code, common_dir = self.git(
            "rev-parse --git-common-dir", ["rev-parse", "--path-format=absolute", "--git-common-dir"], path
        )
        if common_code != 0:
            # git < 2.31 has no --path-format; its answer is relative to the worktree.
            common_code, rel_common = self.git("rev-parse --git-common-dir", ["rev-parse", "--git-common-dir"], path)
            common_dir = os.path.abspath(os.path.join(path, rel_common)) if rel_common else ""
        if common_code != 0 or not common_dir:
            return None, f"无法确定该 worktree 的 git 目录位置{_PROBE_FAILED}"
        head_code, head = self.git("symbolic-ref", ["symbolic-ref", "--quiet", "HEAD"], path)
        if head_code == DID_NOT_RUN:
            return None, f"无法读取 HEAD 状态{_PROBE_FAILED}，不能确认移除后 commit 仍可找回"
        top_code, top = self.git("rev-parse --show-toplevel", ["rev-parse", "--show-toplevel"], path)
        return _Where(common_dir, top if top_code == 0 and top else path,
                      head if head_code == 0 and head else "HEAD"), None

    def _worktrees_in(self, folder: str) -> list[str] | None:
        """The nearest directories under `folder` with a `.git`, of whichever repository; None when it is too large or
        cannot be read. Off the disk: git's own list knows one repository, and one spelling of each path."""
        found = []

        def enter(entry: os.DirEntry) -> bool:
            if not _real_dir(entry):
                return False
            if os.path.exists(os.path.join(entry.path, ".git")):
                found.append(entry.path)
                return False
            return True

        try:
            for _entry in _scan(folder, enter, lambda stage: self.at(stage, folder)):
                pass
        except (_TooManyEntriesError, OSError):
            return None
        return found

    def _plain_folder(self, path: str) -> bool:
        """Is `path` just a folder someone keeps in `.worktrees/`? Git answers there for the repository around it,
        whose changes are not what the deletion takes. No worktree is around it or in it, nor registered there and
        without its `.git`. In Claude Code's own container what is left was a worktree."""
        folder = around = os.path.realpath(path)
        while os.path.basename(around) != ".worktrees":
            if os.path.exists(os.path.join(around, ".git")) or os.path.dirname(around) == around:
                return False
            around = os.path.dirname(around)
        if os.path.exists(os.path.join(around, ".git")) or self._worktrees_in(folder) != []:
            return False
        registered = self._worktree_paths(path, path)
        return registered is not None and not any(_path_is_inside(worktree, path) for worktree in registered)

    def _outside_git(self, path: str) -> tuple[_Where, str | None, list[str]]:
        """`worktree` for a directory in no working tree (repositories side by side, a bare one): what is in it."""
        found = self._worktrees_in(path)
        if found is None:
            return _NOT_GIT, "目录太大或读不全，无法确认里面没有带未提交工作的 worktree", []
        kept = []
        for root in found:
            _, reason, kept_here = self.worktree(root)
            if reason:
                return _NOT_GIT, f"里面的 {os.path.relpath(root, path)} {reason}", []
            kept += kept_here
        return _NOT_GIT, None, kept

    def _manifest(self, path: str) -> _Manifest:
        """The committed regenerable lists of this worktree and of the main checkout, as one."""
        stdin_text = "".join(request + "\n" for request in _MANIFEST_REQUESTS)
        code, out = self.git("cat-file", ["cat-file", "--batch"], path, stdin_text=stdin_text)
        return _parse_manifest(["\n".join(_manifest_lines(out))] if code == 0 else [])

    def worktree(self, path: str) -> tuple[_Where, str | None, list[str]]:
        """Read-only "is it safe to tear down this worktree" assessment: (where, block reason, kept).

        A reason is set when the teardown would really lose content - uncommitted
        or untracked changes, orphaned commits, ignored-and-unrecoverable files,
        refs that live inside the directory - or when the probe could not be
        completed (conservative). A path with no git state of its own comes back
        with an empty _Where. `kept` describes what goes with the
        teardown without counting (links, listed regenerable directories).
        """
        where, reason = self._where(path)
        if where is _NOT_GIT:
            return self._outside_git(path)
        if where is None or self._plain_folder(path):
            return _NOT_GIT, reason, []

        # Uncommitted work outranks everything else and is cheap to find.
        # The '.' pathspec keeps the question about the directory being deleted:
        # at a worktree root it changes nothing, but for a plain subdirectory of
        # some other repo it stops the containing repo's unrelated edits from
        # being reported as this target's uncommitted work. -z gives paths as
        # they are (no quoting of spaces or non-ASCII names).
        # --no-optional-locks so a read-only probe never writes to the target.
        # --untracked-files=normal: a repository may be told not to list them.
        status_code, status_out = self.git(
            "status",
            ["--no-optional-locks", "status", "--porcelain", "--untracked-files=normal", "--ignored", "-z", "."], path
        )
        if status_code != 0:
            # The locate step already proved this IS a working tree, so a failure
            # here is a failed probe, not an absence of findings.
            return where, f"无法读取该 worktree 的 git 状态{_PROBE_FAILED}，不能确认其中没有未提交工作", []
        content = _Holdings(where.toplevel, lambda: self._manifest(path),
                            lambda stage: self.at(stage, path)).content(_status_entries(status_out))
        refused = f"（{_MANIFEST} 里这些条目被拒、未生效：{'、'.join(content.refused)}）" if content.refused else ""
        if content.changed:
            return where, f"存在未提交/未跟踪变更（{_sample(content.changed)}）{refused}", []

        precious_reason = None
        if content.precious:
            described = [_describe(where.toplevel, rel, lambda stage: self.at(stage, path))
                         for rel in content.precious[:_SAMPLE_LIMIT]]
            precious_reason = (
                f"存在被 .gitignore 忽略、git 完全兜不住的文件（{_sample(described, len(content.precious))}）——"
                f"它们不在任何 commit 里，删掉即永久消失{refused}。确实可再生的目录可以列进仓库根目录的 "
                f"{_MANIFEST}（每行一个相对路径或 **/名字，提交后生效）"
            )

        repo_key = os.path.realpath(where.common)
        if _path_is_inside(where.common, path):
            # Its refs are inside the directory being torn down, so nothing local
            # outlives it. Only a remote-tracking ref proves a copy exists elsewhere.
            determined, orphans = self.orphan_commits(path, "HEAD", namespaces=("refs/remotes",), repo_key=repo_key)
            lost = "该目录是自带 .git 的独立仓库（不是链接 worktree），删除会连同它的全部分支/引用一起消失，"
            if not determined:
                return where, lost + "且无法确认远端还有副本（探测失败/无远端跟踪引用）", []
            if orphans:
                return where, lost + f"而这些 commit 在任何远端跟踪引用上都没有副本（{_format_orphans(orphans)}）", []
            return where, precious_reason, content.kept

        if where.head.startswith("refs/heads/"):
            # Attached: the branch outlives the worktree; the note on it comes last.
            return where, precious_reason, content.kept

        determined, orphans = self.orphan_commits(path, "HEAD", repo_key=repo_key)
        if not determined:
            return where, "HEAD 处于游离状态（detached），且无法完成可达性探测（git 探测失败/超时）", []
        if orphans:
            return where, (
                f"HEAD 处于游离状态（detached），有 commit 不被任何分支/远端/tag 引用"
                f"（{_format_orphans(orphans)}），移除后将无法找回"
            ), []
        return where, precious_reason, content.kept

    def _branch_note(self, target: str, where: _Where) -> str:
        """The advisory on an attached worktree: the branch survives, and whether it is the last reference."""
        branch = where.head.removeprefix("refs/heads/")
        remaining = self.look.remaining()
        if remaining is not None and remaining < _ADVISORY_RESERVE_S:
            return (
                f"HEAD 附着在分支「{branch}」上，移除 worktree 不会删除该分支；"
                "评估预算不够，没有检查它是不是这些 commit 的唯一引用，删该分支前请自行确认"
            )
        determined, orphans = self.orphan_commits(
            target, where.head, exclude_refs=(where.head,), repo_key=os.path.realpath(where.common)
        )
        if not determined:
            return (
                f"HEAD 附着在分支「{branch}」上，移除 worktree 不会删除该分支；"
                "但无法确认这些 commit 是否还有别的引用（探测失败），删该分支前请自行确认"
            )
        if orphans:
            # The advisory is also an instruction, so it must not point at a
            # cleanup that destroys the work: this branch is the only ref left.
            return (
                f"HEAD 附着在分支「{branch}」上，移除 worktree 不会删除该分支；"
                f"但该分支是这些 commit 的唯一引用（{_format_orphans(orphans)}），"
                f"之后再 git branch -d/-D {branch} 就会真的丢掉它们"
            )
        return (
            f"HEAD 附着在分支「{branch}」上，移除 worktree 不会删除该分支"
            f"（commit 仍可从 {branch} 到达）；要连分支一起清掉需另行 git branch -d/-D"
        )

    # ── the command line's targets ──────────────────────────────────────────

    def _worktree_paths(self, cwd: str, operand: str) -> list[str] | None:
        """The worktrees of the repository at `cwd`, from git's own list; None outside a repository."""
        key = os.path.realpath(cwd)
        if key not in self._worktree_lists:
            self.check_deadline(operand)
            code, out = self.git("worktree list", ["worktree", "list", "--porcelain"], cwd)
            self.check_deadline(operand)
            if code == DID_NOT_RUN:
                raise refuse(
                    f"[OS BLOCK] 拒绝删除 worktree {operand}：git 探测无法完成（git 不可用/超时），"
                    f"无法确认它指向哪个 worktree。{_MANUAL}", operand, UNVERIFIED)
            self._worktree_lists[key] = (
                [ln[len("worktree "):] for ln in out.splitlines() if ln.startswith("worktree ")] if code == 0 else None
            )
        return self._worktree_lists[key]

    def removal_targets(self, removals: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """(directory, how) for each `git worktree remove` operand: every worktree git may take it for.

        An existing directory of that name is assessed too, as before: outside a
        repository, or not a worktree, git refuses and nothing is lost either way.
        """
        targets: list[tuple[str, str]] = []
        for cwd, operand in removals:
            typed = operand  # as git gets it: the shell has expanded `~` already (teardown_plan)
            path = os.path.abspath(os.path.join(cwd, typed))
            listed = self._worktree_paths(cwd, operand)
            self.at(f"检查目录 {cwd}", operand)
            if listed is None and not os.path.isdir(cwd):
                raise refuse(
                    f"[OS BLOCK] 拒绝删除 worktree {operand}：执行目录 {cwd} 在评估时还不存在，"
                    f"无法确认它指向哪个 worktree。{_MANUAL}", operand, UNVERIFIED)
            check = lambda stage, op=operand: self.at(stage, op)  # noqa: E731
            found = (_worktrees_named(listed, typed, path, check) if listed else []) + (
                [path] if os.path.isdir(path) else [])
            if not found and not _PLAIN_OPERAND_RE.fullmatch(operand):
                # Resolved to nothing, but the word still carries shell syntax: what git gets
                # is not what was read, so git may well find a worktree in it.
                raise refuse(
                    f"[OS BLOCK] 拒绝删除 worktree {operand}：解析不出它指向哪个 worktree"
                    f"（操作数里还带着 shell 语法），无法确认它没有未提交工作。请写成单独的字面路径。{_MANUAL}",
                    operand, UNVERIFIED)
            targets.extend((p, "删除 worktree") for p in found)
        return targets

    def teardowns(self, teardowns: list[tuple[str, str]]) -> list[tuple[str, _Where]]:
        """Assess each directory once, in the order the command line reaches it: the attached ones, for notes.

        `rm -rf .claude/worktrees .claude/worktrees/wf_a` names wf_a twice. The
        deadline is checked on both sides of every assessment: a verdict that was
        reached with the budget exhausted may rest on a probe the deadline cut
        short, so it is not trusted in either direction.
        """
        attached: list[tuple[str, _Where]] = []
        seen: set[str] = set()
        for target, via in teardowns:
            key = os.path.realpath(target)
            if key in seen:
                continue
            seen.add(key)
            self.check_deadline(target)
            where, reason, kept = self.worktree(target)
            self.check_deadline(target)
            if reason:
                command = (f"rm -rf {shlex.quote(target)}" if via.startswith("用 rm")
                           else f"{_git_prefix(where, target)} worktree remove --force {shlex.quote(target)}")
                raise refuse(
                    f"[OS BLOCK] 拒绝{via} {target}：{reason}。{_KEEP_ADVICE}{_MANUAL}"
                    f"{_paste_line(self.host, command)}",
                    target, _teardown_variant(reason),
                )
            if kept:
                self.kept_notes.append(f"[安全] 注意：删除 {target} 会一并删掉这些不算待保护的内容：{_sample(kept)}")
            if where.head.startswith("refs/heads/") and not _path_is_inside(where.common, target):
                attached.append((target, where))
        return attached

    def deletions(self, deletions: list[Deletion]) -> None:
        """Every ref the line deletes, probed against the union of them all, per repository.

        A repository is its git common directory, whichever of its worktrees or
        subdirectories the deletion runs in: `git branch -D a; git -C src branch -D b`
        in one repository may not let a and b vouch for each other. A ref deleted in a
        forced form anywhere on the line is never left to git's own check (D4).
        """
        forced = {_norm_ref(d.ref) for d in deletions if not d.plain}
        for repository, items in self._by_repository(deletions).items():
            self._repo_deletions(repository, items, forced)

    def _by_repository(self, deletions: list[Deletion]) -> dict[str, list[Deletion]]:
        """The deletions grouped by repository; those git says run outside any repository are left out."""
        common: dict[str, str | None] = {}  # realpath(cwd) -> repository key, None outside a repository
        groups: dict[str, list[Deletion]] = {}
        for deletion in deletions:
            where = os.path.realpath(deletion.cwd)
            if where not in common:
                self.check_deadline(deletion.name)
                code, out = self.git("rev-parse --git-common-dir", ["rev-parse", "--git-common-dir"], deletion.cwd)
                self.check_deadline(deletion.name)
                if code == DID_NOT_RUN:
                    raise self._blocked_ref(deletion, _GIT_UNAVAILABLE_REF)
                if code != 0 and not os.path.isdir(deletion.cwd):
                    raise self._blocked_ref(deletion, f"执行目录 {deletion.cwd} 在评估时还不存在，无法确认是哪个仓库")
                # Non-zero in a directory that exists: git says it is no repository, and its own error is the answer.
                common[where] = os.path.realpath(os.path.join(deletion.cwd, out)) if code == 0 and out else None
            if common[where] is not None:
                groups.setdefault(common[where], []).append(deletion)
        return groups

    def _blocked_ref(self, deletion: Deletion, reason: str) -> RefusedError:
        advice = "先合并或推送备份；" if deletion.verb != "删除引用" else "先给这些 commit 留一个分支或 tag；"
        return refuse(
            f"[OS BLOCK] 拒绝{deletion.verb} {deletion.name}：{reason}。{advice}{_MANUAL}"
            f"{_ref_paste(self.host, deletion.cwd, deletion.ref, deletion.verb)}",
            deletion.name, _teardown_variant(reason),
        )

    def _left_to_git(self, items: list[Deletion], forced: set[str]) -> set[str]:
        """The refs git's own merge check settles: every `-d` of them runs where HEAD is attached.

        Ruling D4 (task 8fd94cd7). git deletes such a branch only when it is merged
        into HEAD or into its upstream; with HEAD on a branch both are refs that
        outlive the deletion, which is S4's own criterion. Detached, "merged into
        HEAD" can mean reachable from nothing but HEAD, so the full probe runs. HEAD
        belongs to a worktree, not to the repository: it is asked where each deletion
        runs, and one `-d` of a ref run where HEAD is detached sends that ref to the
        full probe however many others run attached. A ref the line also deletes in a
        forced form (`-d x || -D x`) is probed whatever git would refuse. These refs
        still count as doomed for every other deletion on the line.
        Residual: a line that detaches HEAD before its `-d` is judged attached.
        """
        attached: dict[str, bool] = {}
        settled: set[str] = set()
        probed = set(forced)
        for item in items:
            key = _norm_ref(item.ref)
            if not item.plain:
                probed.add(key)
                continue
            where = os.path.realpath(item.cwd)
            if where not in attached:
                code, _head = self.git("symbolic-ref", ["symbolic-ref", "--quiet", "HEAD"], item.cwd)
                attached[where] = code == 0
            (settled if attached[where] else probed).add(key)
        return settled - probed

    @staticmethod
    def _stored(items: list[Deletion], refs: dict[str, list[str]], skip: set[str]
                ) -> list[tuple[Deletion, list[str]]]:
        """Each deletion with every stored ref its name may stand for (`refs`, by folded name: one ref
        too many can only block); a ref that does not exist cannot lose anything."""
        doomed: dict[str, Deletion] = {}
        for item in items:
            doomed.setdefault(_norm_ref(item.ref), item)
        return [(item, refs[key]) for key, item in doomed.items() if key not in skip and key in refs]

    def _repo_deletions(self, repository: str, items: list[Deletion], forced: set[str]) -> None:
        """One repository's doomed refs: one listing, one joint rev-list, attribution only on a finding."""
        first = items[0]
        cwd = first.cwd
        left_to_git = self._left_to_git(items, forced)
        if all(_norm_ref(item.ref) in left_to_git for item in items):
            return
        refs = self._all_refs(repository, cwd)
        self.check_deadline(first.name)
        if refs is None:
            raise self._blocked_ref(first, _REACH_UNKNOWN)
        self.at(f"比对本行要删的 {len(items)} 条引用与仓库里的 {len(refs)} 条引用", first.name)

        doomed = {_norm_ref(item.ref) for item in items}
        prefixes = tuple(ns + "/" for ns in _REACHABILITY_REF_NAMESPACES)
        by_name: dict[str, list[str]] = {}
        for ref in refs:
            by_name.setdefault(_norm_ref(ref), []).append(ref)
        keep = [ref for name, spelled in by_name.items() if name not in doomed
                for ref in spelled if ref.startswith(prefixes)]
        probed = self._stored(items, by_name, left_to_git)
        if not probed:
            return
        determined, orphans = self._unreached(cwd, [ref for _item, stored in probed for ref in stored], keep)
        self.check_deadline(first.name)
        if not determined:
            raise self._blocked_ref(probed[0][0], _REACH_UNKNOWN)
        if not orphans:
            return
        for item, stored in probed:
            self.check_deadline(item.name)
            determined, orphans = self._unreached(cwd, stored, keep)
            if not determined:
                raise self._blocked_ref(item, _REACH_UNKNOWN)
            if orphans:
                raise self._blocked_ref(
                    item,
                    f"有 commit 只能从这条引用到达（排除本次命令会删掉的全部引用后，"
                    f"无任何分支/远端/tag 引用：{_format_orphans(orphans)}），删除后将无法找回",
                )
        raise self._blocked_ref(probed[0][0], "无法把找到的孤立 commit 归到某一条引用上，不能确认删除后可找回")

    def notes(self, attached: list[tuple[str, _Where]]) -> list[str]:
        return self.kept_notes + [f"[安全] 注意：worktree {target} {self._branch_note(target, where)}"
                                  for target, where in attached]


def assess(look: Look, teardowns: list[tuple[str, str]], deletions: list[tuple[str, str, str, bool]], *,
           removals: list[tuple[str, str]] = (), host: Host, limit: Limit, why: str = "") -> list[str]:
    """Judge one command line's teardown targets: the advisories of a pass, or RefusedError on the first loss found.

    `teardowns`: (directory, how it is being torn down); `removals`: (directory
    `git worktree remove` runs in, operand as written), resolved here the way git
    resolves it; `deletions`: (directory the deletion runs in, doomed full refname,
    how the message names it, a plain `-d`). `why`: what made the line a teardown.
    """
    run = Assessment(look, host, limit, why)
    planned = [Deletion(*deletion) for deletion in deletions]
    run.n_targets = len({os.path.realpath(t) for t, _ in teardowns}) + len(removals) + len(
        {(os.path.realpath(d.cwd), _norm_ref(d.ref)) for d in planned}
    )
    attached = run.teardowns(list(teardowns) + run.removal_targets(list(removals)))
    run.deletions(planned)
    return run.notes(attached)
