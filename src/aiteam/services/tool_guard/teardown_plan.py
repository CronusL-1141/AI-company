"""What a command line tears down (S4): worktree directories and refs, read before anything is probed.

A line that removes a worktree, recursively deletes one, or deletes a branch or a ref gets a
plan: every directory and every ref that would go, and every target the line does not pin
down. Whether tearing them down loses work is teardown_guard's
(docs/worktree-teardown-guard-design.md).
"""

from __future__ import annotations

import functools
import os
import re
from typing import NamedTuple

from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.line_walk import (
    DIRECTORY_CHANGERS,
    UNPAIRED,
    SimpleCommand,
    git_place,
    place_of,
    readings,
)
from aiteam.services.tool_guard.look import Look, OutOfTimeError
from aiteam.services.tool_guard.places import (
    expand_home,
    git_invocations,
    is_branch_switch,
    is_relative,
    moved_into,
    resolve_path,
)
from aiteam.services.tool_guard.shell_names import WHY_NEVER_ASSIGNED

# ── S4 command recognition: tokens, not one regex per spelling ────────────
#
# Regex-per-spelling was measured to leak, badly. `-ff`, `-f --`,
# `--delete --force`, `-D -f`, `git -C <dir> branch -D`, `cd <dir> && git branch -D`,
# a trailing `xargs git branch -D`, a backslash line continuation and a second
# operand after the first all slipped through while really destroying refs or
# worktrees. The failure mode is structural: every new spelling is a new hole,
# and a hole in a hard-block guard is a silent loss.
#
# So the command line is tokenized once and the teardown verbs are recognized on
# tokens: any leading-dash token is a flag, `--` ends the flag section, every
# operand is examined (not just the first), and an operand the tokenizer cannot
# pin down (variable, command substitution) blocks instead of being skipped. A
# variable assigned an absolute path earlier on the same line is pinned down: it
# is expanded before the tokens are read (readings, shared with S5).

# A line that mentions Claude Code's worktree directory and recursively removes
# something it cannot name is read as removing worktrees (rm heuristics below).
_WORKTREES_MARKER = ".claude/worktrees"
# Directories that hold worktrees: Claude Code's, and the in-repo `.worktrees/` some
# repositories use. An rm operand inside one of them names a worktree, and so does what
# hands an rm its operands at runtime (_fed_container). Only the first counts as a
# mention of the whole line: measured over 21 days of real commands, `.worktrees` in the
# line-mention heuristic added 11 blocks, all on scratch directories, and caught nothing.
_WORKTREE_CONTAINERS = (_WORKTREES_MARKER, ".worktrees")
_CONTAINER_RE = re.compile(rf"(?:^|/)({'|'.join(map(re.escape, _WORKTREE_CONTAINERS))})(?=/|$)")


def _container_in(text: str):
    """Where a worktree container is named in `text` (Windows separators read as /), or None."""
    return _CONTAINER_RE.search(text.replace("\\", "/"))


_PLAIN_DELETE_FLAGS = frozenset({"-d", "--delete", "-q", "--quiet"})


class BranchDeletion(NamedTuple):
    is_delete: bool
    refs: list[str]  # doomed full refnames
    unknown: list[str]  # operands only known at runtime
    verb: str  # how the message names it: 删除分支 (-d), 强删分支 (-D, -f), 删除远端跟踪分支 (-r)
    plain: bool  # a local -d/--delete with only -q besides: git itself refuses an unmerged branch


def _branch_delete_refs(args: list[str]) -> BranchDeletion:
    """Parse `branch ...` tokens into a BranchDeletion.

    Covers -d/-D/--delete in any order or combination with --force/-f/-q, plus
    -r/--remotes (which deletes a remote-tracking ref, equally destructible).
    """
    flags, operands = lx.split_flags_operands(args[1:])
    is_delete = remote = forced = False
    for flag in flags:
        is_delete = is_delete or lx.deletes_branch(flag)
        if flag.startswith("--"):
            name = flag.split("=", 1)[0]
            remote = remote or name == "--remotes"
            forced = forced or name == "--force"
        else:
            remote = remote or "r" in flag[1:]
            forced = forced or bool(set(flag[1:]) & set("Df"))
    if not is_delete:
        return BranchDeletion(False, [], [], "", False)
    verb = "删除远端跟踪分支" if remote else ("强删分支" if forced else "删除分支")
    plain = not (remote or forced) and all(
        f in _PLAIN_DELETE_FLAGS or (not f.startswith("--") and set(f[1:]) <= set("dq")) for f in flags
    )
    namespace = "refs/remotes/" if remote else "refs/heads/"
    refs: list[str] = []
    unknown: list[str] = []
    for op in operands:
        if lx.is_indeterminate_token(op):
            unknown.append(op)
        elif op.startswith("refs/"):
            refs.append(op)
        else:
            refs.append(namespace + op)
    if not refs and not unknown:
        # `... | xargs git branch -D`: the operands arrive at runtime.
        unknown.append(_NO_OPERAND)
    return BranchDeletion(True, refs, unknown, verb, plain)


def _rm_worktree_targets(look: Look, operand: str, cwd: str) -> tuple[list[str], bool]:
    """Worktree directories a recursive `rm` operand would destroy: (directories, cannot tell).

    Covers the shapes the old regex missed: a worktree container itself, a glob
    over it, and a parent that merely contains it - each of which takes every
    worktree with it. "Cannot tell" is an operand inside a container that is only
    known at runtime.
    """
    container = _container_in(operand)
    if lx.is_indeterminate_token(operand):
        return [], container is not None
    if any(ch in operand for ch in "*?["):
        if container is None:
            return [], False
        pattern = operand if os.path.isabs(operand) else os.path.join(cwd, operand)
        return look.dirs_matching(expand_home(pattern)), False

    target = resolve_path(operand, cwd)
    if container is not None:
        if container.end() == len(operand.replace("\\", "/").rstrip("/")):
            return look.child_dirs(target), False
        return ([target] if look.is_dir(target) else []), False
    # A linked worktree anywhere on disk, recognized without spawning git: only
    # a linked worktree has `.git` as a FILE (a gitdir pointer) instead of a
    # directory. Worktrees are not always parked in a container - the real repo
    # that motivated this guard keeps one in /tmp - and a plain `rm -rf` there
    # loses uncommitted work exactly the same way.
    if look.is_linked_worktree(target):
        return [target], False
    # A parent that contains a worktree container takes all of them with it.
    return [d for name in _WORKTREE_CONTAINERS for d in look.child_dirs(os.path.join(target, name))], False


_NO_OPERAND = "(无操作数)"
_REWRITE_HINT = (
    "改写：用字面路径或分支名；要用变量，就在同一行先写 W=<值>，用 ; 或换行与后面的命令分开"
    "（不要放在 &&、||、管道或 if/while/case 里）；for 循环的变量放在循环体里用，"
    "要在循环之后用，就把循环写在行首或 ; 之后"
)
_CWD_HINT = "改写：用绝对路径，或写成 git -C /绝对路径 …，或 cd /绝对路径 && …（cd 本身不能带变量）"


def _runtime_detail(token: str, why: dict) -> str:
    """`token（W 在 && 之后赋值…）`: each runtime-only part of a word, with why it is unknown.

    A reason that is no word (`_MOVED_UNSURE`) comes back as it is.
    """
    if token == _NO_OPERAND:
        return "没有操作数（目标来自管道或 xargs，要到运行时才有）"
    if not lx.is_indeterminate_token(token):
        return token
    notes = [f"{name} {why.get(name) or WHY_NEVER_ASSIGNED}" for name in lx.references(token)]
    if "$(" in token or "`" in token:
        notes.append("命令替换的结果要到运行时才有")
    if "{}" in token:
        notes.append("{} 是 find -exec 的占位符")
    return f"{token}（{'；'.join(notes) or '值要到运行时才有'}）"


class TeardownPlan(NamedTuple):
    teardowns: list[tuple[str, str]]  # (directory, how it is torn down)
    deletions: list[tuple[str, str, str, bool]]  # (directory it runs in, doomed refname, verb, plain -d)
    undetermined: list[tuple[str, str]]  # (reason, target): parse-level "cannot tell", each blocks
    removals: list[tuple[str, str]]  # `git worktree remove` operands as written, with the directory git runs in


# Git commands that may move or detach the HEAD a later `branch -d` is checked
# against (the D4 fast path rests on it staying put for the whole line). Not
# merge: it moves an attached HEAD's branch forward and never detaches it, so
# "merged into HEAD" still means "reachable from a ref that survives"; leaving it
# out keeps `git merge --ff-only X && git branch -d X` to git (ruling D4).


_HEAD_MOVERS = frozenset({"reset", "rebase", "bisect", "pull"})
_ANYWHERE, _IN_SUBMODULES = "anywhere", "in submodules"


def _moves_head(args: list[str]) -> str:
    """Where a git subcommand may move or detach a HEAD before a later `branch -d` runs.

    _ANYWHERE, _IN_SUBMODULES (`submodule update/foreach` detach the submodules'
    HEADs, not the one where it runs), or "" when it leaves every HEAD alone.
    """
    if not args:
        return ""
    if args[0] in ("checkout", "switch"):
        return _ANYWHERE if is_branch_switch(args) else ""
    if args[0] == "commit":
        return _ANYWHERE if "--amend" in args[1:] else ""
    command, action, rest = lx.git_subcommand(args)
    if command == "worktree":
        return _ANYWHERE if action == "add" and any(a in ("--detach", "-d") for a in rest) else ""
    if command == "submodule":
        return _IN_SUBMODULES if action in ("update", "foreach") else ""
    return _ANYWHERE if command in _HEAD_MOVERS else ""


class HeadMoves:
    """Where git commands earlier on the line may have moved or detached a HEAD (D4's fast path)."""

    def __init__(self) -> None:
        self.anywhere = False
        self.elsewhere: list[str] = []  # HEADs moved everywhere but in these directories

    def note(self, call_cwd: str, args: list[str]) -> None:
        scope = _moves_head(args)
        if scope == _ANYWHERE:
            self.anywhere = True
        elif scope == _IN_SUBMODULES:
            self.elsewhere.append(os.path.realpath(call_cwd))

    def may_have_moved(self, look: Look, cwd: str) -> bool:
        here = look.real(cwd)
        return self.anywhere or any(here != base for base in self.elsewhere)


def plan_teardowns(look: Look, cmd: str, base_cwd: str) -> TeardownPlan:
    """What a command line tears down, read before anything is probed.

    Planning happens before assessment for one reason that is not stylistic: the
    exclusion set for the reachability probe has to be the union of every ref the
    WHOLE line destroys. Probing one ref at a time, excluding only itself, lets
    `git branch -D worktree-x worktree-x-backup` pass because each one is still
    reachable from the other - both were then deleted and the commits orphaned
    (measured, and a regression against the pre-2026-08-14 guard).

    A target read against a directory the line does not pin down (`cd "$X" &&`,
    `git -C "$X"`) is not pinned down either: a relative worktree path, a branch
    or a ref there is "cannot tell", like an operand that only exists at runtime.
    """
    plan = TeardownPlan([], [], [], [])
    # Backslash-newline is a continuation, not a command boundary.
    joined = re.sub(r"\\[ \t]*\n", " ", lx.strip_heredocs(cmd))
    # A worktree path arriving through a pipe (`... | xargs rm -rf`,
    # `find ... -exec rm -rf {} +`) is not in the token list at all, so the only
    # honest reading of "recursive rm, no resolvable target, but this line is
    # about the worktrees directory" is "cannot determine".
    mentions_worktrees = _WORKTREES_MARKER in joined.replace("\\", "/")

    # `cd x && git branch -D y` probes the repo at x, not the event cwd: the walk keeps each command's directory.
    # Each reading is planned on its own, in its own order (a HEAD moved earlier in it); the plans are one.
    for commands, paired in readings(look, cmd, base_cwd):
        reading = TeardownPlan([], [], [], [])
        moves = HeadMoves()
        for command in commands:
            _plan_command(look, reading, command, moves, mentions_worktrees, cmd)
        if not paired and (reading.teardowns or reading.deletions or reading.removals):
            reading.undetermined.append(
                (f"拆除 worktree 或分支：{UNPAIRED}，拆除目标判不出，请写成单独一条简单命令", "unpaired"))
        for items, more in zip(plan, reading):  # what another reading planned already is planned once
            known = set(items)
            items.extend(item for item in more if item not in known)
    return plan


def _plan_command(look: Look, plan: TeardownPlan, command: SimpleCommand, moves: HeadMoves, mentions_worktrees: bool,
                  cmd: str) -> None:
    """What one command of the line `cmd` tears down, into `plan`; `moves`: the HEADs moved earlier in its
    reading."""
    try:
        if lx.command_name(command.tokens)[0] in DIRECTORY_CHANGERS:
            return
        for run, flags, operands in lx.rm_invocations(command.tokens, command.runs):
            if lx.recursive_flag(flags):
                _plan_rm(look, plan, command, run, operands, mentions_worktrees, cmd)
        for call in git_invocations(command.tokens, command.cwd, command.runs):
            if lx.git_teardown(call.args):
                _plan_git(look, plan, command, call.cwd, call.args, git_place(look, command, call).why,
                          moves.may_have_moved(look, call.cwd))
            moves.note(call.cwd, call.args)
    except OutOfTimeError:
        raise
    except Exception:
        # A parser defect must not brick every Bash call, but it also must
        # not silently disarm the guard: only a segment that looks like a
        # teardown resolves to BLOCK, anything else is left alone.
        lowered = command.segment.lower()
        if _container_in(lowered) or re.search(
            r"\b(worktree\s+remove|branch\s+-{1,2}\w*d|update-ref)", lowered
        ):
            plan.undetermined.append(
                (f"解析这段命令时出错，无法确认它会删掉什么：{command.segment[:80]}", command.segment[:80])
            )


def _fed_container(command: SimpleCommand, run: lx.Run, cmd: str) -> str:
    """The worktree container named by what hands an rm operands at runtime (lx.fed_at_runtime), as an rm operand
    would name it (_container_in): the commands piped into its xargs (`printf .worktrees/a | xargs rm -rf`), the
    words of its find before it (`find .worktrees -name a -exec rm -rf {} +`); a name among them by what the line
    assigns it (`W=$PWD/.worktrees; ls -d "$W"/* | xargs rm -rf`). "" for none (design §3.4)."""
    words = command.fed.words() if "xargs" in run.via and command.fed else []
    if "find" in run.via:
        find = max((r.at for r in command.runs if r.at < run.at and lx.program_name(command.tokens[r.at]) == "find"),
                   default=run.at)
        words += command.tokens[find + 1:run.at]
    names = dict.fromkeys(name for word in words for name in lx.references(word))  # each once, in order
    if names:
        assigned = _line_assignments(cmd)
        words += [value for name in names for value in assigned.get(name, ())]
    found = next(filter(None, (_container_in(word) or _container_in(word.partition("=")[2]) for word in words)), None)
    return found.group(1) if found else ""


@functools.lru_cache(maxsize=4)
def _line_assignments(cmd: str) -> dict[str, tuple[str, ...]]:
    """Each value the line assigns a name, as written (lx.reads): read once per line, whichever of its executors'
    rms asks (_fed_container; once per rm, a line of a few hundred `... | xargs rm` took seconds)."""
    values: dict[str, dict[str, None]] = {}  # each name's values, once each, in order
    for words, _runs in lx.reads(cmd):
        for found in filter(None, map(lx.assignment, words)):
            values.setdefault(found.name, {})[found.value] = None
    return {name: tuple(found) for name, found in values.items()}


def _unknown_directory(subject: str, where: str, why: dict, consequence: str) -> str:
    return (f"{subject}：命令在哪个目录执行要到运行时才确定（{_runtime_detail(where, why)}），"
            f"{consequence}。{_CWD_HINT}")


def _plan_rm(look: Look, plan: TeardownPlan, command: SimpleCommand, run: lx.Run, operands: list[str],
             mentions_worktrees: bool, cmd: str) -> None:
    """A recursive rm (`run` of `command`, on the line `cmd`): every worktree directory it takes down, or why that
    cannot be told.

    Where it runs may not be judged (`where`). A relative operand is "cannot tell"
    in a directory written as a variable (`env -C "$X"`, `cd "$X" &&`), and, in one
    that is not there yet or was changed inside a compound structure, when it names
    a worktree container or the line is about worktrees (below). Not in every case
    for those: a directory the line itself creates holds only what the line puts
    there, and replaying 21 days of real commands with every such rm blocked added
    hundreds of blocks on scratch directories. An rm an executor puts operands into at
    runtime (lx.fed_at_runtime: xargs, its -I string, find's `{}`) has operands only
    known then, whatever else it is given: what feeds it is read (_fed_container).
    """
    cwd, dirs = moved_into(run.dirs, command.cwd)
    where = place_of(look, command, cwd, dirs, created_counts=False).why
    handed = lx.fed_at_runtime(command.tokens, run)
    via = "用 rm -rf 删除 worktree 目录"
    found = 0
    for operand in operands:
        if where and is_relative(operand) and (_container_in(operand) or (
                lx.is_indeterminate_token(where) and not lx.is_indeterminate_token(operand))):
            plan.undetermined.append((_unknown_directory(
                via, where, command.why, f"相对路径 {operand} 解析不出指向哪里"), operand))
            found += 1
            continue
        targets, runtime = _rm_worktree_targets(look, operand, cwd)
        if runtime:
            plan.undetermined.append((
                f"{via}：删除目标 {_runtime_detail(operand, command.why)} 解析不出会删掉哪些 worktree。{_REWRITE_HINT}",
                operand))
            found += 1
        found += len(targets)
        plan.teardowns.extend((t, via) for t in targets)
    if found and not handed:
        return
    runtime_operands = handed or not operands or any(lx.is_indeterminate_token(op) for op in operands)
    if not (runtime_operands or (where and any(is_relative(op) for op in operands))):
        return
    if mentions_worktrees:
        plan.undetermined.append((
            f"{via}：命令提到了 {_WORKTREES_MARKER}，但删除目标来自管道/find/变量或运行时才确定的目录"
            "（解析不出具体路径）", _WORKTREES_MARKER))
    elif handed and (named := _fed_container(command, run, cmd)):
        plan.undetermined.append((
            f"{via}：删除目标由 xargs 或 find 在运行时交给 rm，交给它的命令提到了 {named}（解析不出具体路径）", named))


def _plan_git(look: Look, plan: TeardownPlan, command: SimpleCommand, call_cwd: str, args: list[str], where: str,
              head_moved: bool = False) -> None:
    """One git call: a worktree removal, a branch deletion or a ref deletion, if it is one.

    `where` is what makes the call's directory unknown ("" when known); `head_moved`
    that a git command earlier on the line may have moved a HEAD, so no plain `-d`
    after it is left to git's own check (D4's fast path stands on HEAD staying put).
    """
    if not args:
        return
    verb, action, rest = lx.git_subcommand(args)
    if verb == "worktree" and action == "remove":
        _flags, operands = lx.split_flags_operands(rest)
        runtime = [op for op in operands if lx.is_indeterminate_token(op)]
        if not operands or runtime:
            what = _runtime_detail(runtime[0] if runtime else _NO_OPERAND, command.why)
            plan.undetermined.append((f"删除 worktree：操作数 {what}，解析不出可用的 worktree 路径。{_REWRITE_HINT}",
                                      runtime[0] if runtime else "worktree"))
            return
        for op in operands:
            if where and is_relative(op):
                plan.undetermined.append(
                    (_unknown_directory(f"删除 worktree {op}", where, command.why, "相对路径解析不出指向哪里"), op))
            elif not where:
                plan.removals.append((call_cwd, expand_home(op)))  # which worktree git takes it for: teardown_guard
            elif look.is_dir(expand_home(op)):
                plan.removals.append((expand_home(op), expand_home(op)))  # its own repository lists it
    elif args[0] == "branch":
        deletion = _branch_delete_refs(args)
        if not deletion.is_delete:
            return
        for op in deletion.unknown:
            detail = _runtime_detail(op, command.why)
            plan.undetermined.append((f"{deletion.verb}：操作数 {detail} 解析不出确定的分支名。{_REWRITE_HINT}", op))
        _plan_ref_deletions(plan, command, call_cwd, deletion.refs, deletion.verb,
                            deletion.plain and not head_moved, where)
    elif args[0] == "update-ref":
        refs, unknown = lx.update_ref_delete_refs(args)
        for op in unknown:
            plan.undetermined.append(
                (f"删除引用：操作数 {_runtime_detail(op, command.why)} 解析不出确定的引用名。{_REWRITE_HINT}", op))
        _plan_ref_deletions(plan, command, call_cwd, refs, "删除引用", False, where)


def _plan_ref_deletions(plan: TeardownPlan, command: SimpleCommand, call_cwd: str, refs: list[str], verb: str,
                        plain: bool, where: str) -> None:
    """Refs deleted in `call_cwd`; in a directory known only at runtime, which repository's is unknown."""
    for ref in refs:
        name = ref.split("/", 2)[-1]
        if where:
            plan.undetermined.append(
                (_unknown_directory(f"{verb} {name}", where, command.why, "解析不出该去哪个仓库检查这条引用"), name))
        else:
            plan.deletions.append((call_cwd, ref, verb, plain))
