#!/usr/bin/env python3
"""Scan what a release makes public for words that must stay private (release step "公开面扫描").

The word list never lives in this repository: writing it into the tree would publish
what it protects. It is a file kept outside (``--words``), one entry per line: a
literal, or ``re:<pattern>``; both match case-insensitively; blank lines and ``#``
comments are skipped. On top of it, the names of the documents this checkout keeps out
of Git under docs/ (ignored files, and ignored folders by their path) are computed fresh on
every run, from ``--private-docs-from`` (default: the repository scanned).

Six kinds of public surface, between ``--base`` (the previous release) and ``--head``:

  1 message   every commit message in the range, and ``--message`` drafts
  2 patch     every line a commit adds, merges diffed against each parent (content added
              and removed again inside the range is still published with the history);
              with ``--worktree``, the lines its uncommitted changes add
  3 path      every path added, copied or renamed by a commit in the range
  4 untracked with ``--worktree``, the paths and contents of its untracked files, which a
              release commit made there would carry
  5 tag       the message of ``--tag`` (an annotated tag) and ``--tag-message`` drafts
  6 identity  the author, committer and tagger names and e-mails; identities that never
              appeared before ``--base`` are listed apart, for a person to look at

A hit on a line, path or identity that was already public at ``--base`` (the same line
anywhere in its tree, an identity in its history) is not reported again: it shipped
with the previous release. Judging each remaining hit (a real leak, a public model
name, a common word) is the rehearsal's job, not this script's.

Exit: 0 no hit, 1 hits (listed), 2 usage error or no word list (never read as no hit).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
KINDS = {"1": "message", "2": "patch", "3": "path", "4": "untracked", "5": "tag", "6": "identity"}
DOC_NAME_MIN = 8  # shorter stems of private documents are common words
FOLDER_FILES_MAX = 500  # a private folder with more files counts by its path alone
LOOKUP_MAX = 1000  # longest line looked up in the previous release
_RECORD, _FIELD = "\x1e", "\x00"  # git spells them %x1e and %x00 in a format


class Hit(NamedTuple):
    kind: str
    term: str
    where: str
    text: str


class Words:
    """The word list: literals and patterns, all case-insensitive.

    A line is first tested against one pattern for everything (the literals folded into
    a trie, so the test stays fast on the long lines of a built bundle), then for which
    terms it holds.
    """

    def __init__(self, literals: dict[str, str], patterns: list[str]) -> None:
        self.literals = {name: literal.lower() for name, literal in literals.items()}  # shown name -> text
        self.patterns = {f"re:{pattern}": re.compile(pattern, re.I) for pattern in patterns}
        parts = [f"(?:{_trie(sorted(self.literals.values()))})"] if self.literals else []
        parts += [f"(?:{pattern})" for pattern in patterns]
        self.any = re.compile("|".join(parts), re.I) if parts else None

    @property
    def size(self) -> int:
        return len(self.literals) + len(self.patterns)

    @property
    def private_docs(self) -> int:
        return sum(name.startswith("doc:") for name in self.literals)

    def matches(self, text: str) -> list[str]:
        if self.any is None or not self.any.search(text):
            return []
        low = text.lower()
        return ([name for name, literal in self.literals.items() if literal in low]
                + [name for name, pattern in self.patterns.items() if pattern.search(text)])


def _trie(words: list[str]) -> str:
    """One regular expression matching any of ``words``, shared prefixes merged."""
    root: dict = {}
    for word in words:
        node = root
        for char in word:
            node = node.setdefault(char, {})
        node[""] = {}

    def emit(node: dict) -> str:
        branches = [re.escape(char) + emit(child) for char, child in sorted(node.items()) if char]
        if not branches:
            return ""
        body = branches[0] if len(branches) == 1 else f"(?:{'|'.join(branches)})"
        return f"(?:{body})?" if "" in node else body

    return emit(root)


def git(repo: Path, *args: str, check: bool = True) -> str:
    # core.quotePath=false: otherwise non-ASCII paths come out as octal escapes and are never matched.
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], capture_output=True,
                            check=False, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def private_doc_names(checkout: Path) -> list[str]:
    """Names of the documents ``checkout`` keeps out of Git under docs/, as they could be cited.

    Every folder kept out as a whole counts by its path; its files count by name too, unless
    the folder holds more than FOLDER_FILES_MAX of them (a manuscript's chapters and data:
    the folder's path stands for them). Left out: names shorter than DOC_NAME_MIN, single
    plain words (``workflows``, ``architecture``: citing the word cites no document) and
    names a tracked file also bears (they are public already).
    """
    ignored = git(checkout, "ls-files", "--others", "--ignored", "--exclude-standard", "docs/").splitlines()
    tracked_files = git(checkout, "ls-files").splitlines()
    counts: dict[str, int] = {}
    for name in ignored:
        parts = name.split("/")
        if len(parts) > 2:
            counts["/".join(parts[:2])] = counts.get("/".join(parts[:2]), 0) + 1
    folders = sorted(f for f in counts if not any(name.startswith(f"{f}/") for name in tracked_files))
    large = tuple(f"{folder}/" for folder in folders if counts[folder] > FOLDER_FILES_MAX)
    tracked = {Path(name).stem for name in tracked_files}
    stems = {Path(name).stem for name in ignored if not name.startswith(large)}
    return [*folders, *sorted(stem for stem in stems if len(stem) >= DOC_NAME_MIN
                              and not re.fullmatch(r"[A-Za-z]+", stem) and stem not in tracked)]


def load_words(path: Path, private_docs_from: Path) -> Words:
    entries = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    entries = [entry for entry in entries if entry and not entry.startswith("#")]
    literals = {entry: entry for entry in entries if not entry.startswith("re:")}
    literals |= {f"doc:{name}": name for name in private_doc_names(private_docs_from)}
    return Words(literals, [entry[3:] for entry in entries if entry.startswith("re:")])


def _scan(kind: str, items: Iterable[tuple[str, str]], words: Words) -> Iterator[Hit]:
    for where, text in items:
        for term in words.matches(text):
            yield Hit(kind, term, where, text.strip())


def _numbered(path: Path, name: str | None = None) -> Iterator[tuple[str, str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    yield from ((f"{name or path.name}:{n}", line) for n, line in enumerate(text.splitlines(), 1))


def messages(repo: Path, span: str, drafts: list[Path]) -> Iterator[tuple[str, str]]:
    for record in git(repo, "log", "--format=%H%x00%B%x1e", span).split(_RECORD):
        sha, _, body = record.strip("\n").partition(_FIELD)
        yield from ((f"commit {sha[:10]}", line) for line in body.splitlines() if sha)
    for draft in drafts:
        yield from _numbered(draft)


def _added(diff: str, label: str) -> Iterator[tuple[str, str]]:
    path = "?"
    for line in diff.split("\n"):  # not splitlines(): it also splits at the record separator
        if line.startswith(_RECORD):
            label = line[1:]
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and not line.startswith("+++"):
            yield f"{path} ({label})", line[1:]


def patches(repo: Path, span: str, worktree: Path | None) -> Iterator[tuple[str, str]]:
    yield from _added(git(repo, "log", "-p", "--diff-merges=separate", "--no-color", "--no-ext-diff",
                          "--format=%x1ecommit %h", span), "commit ?")
    if worktree is not None:
        yield from _added(git(worktree, "diff", "HEAD", "--no-color", "--no-ext-diff"), "uncommitted")


def paths(repo: Path, span: str) -> Iterator[tuple[str, str]]:
    label = "commit ?"
    for line in git(repo, "log", "--name-status", "--diff-merges=separate", "--diff-filter=ACR",
                    "--format=%x1ecommit %h", span).split("\n"):
        if line.startswith(_RECORD):
            label = line[1:]
        elif "\t" in line:
            yield f"{line.split(chr(9))[0]} ({label})", line.split("\t")[-1]


def untracked(worktree: Path) -> Iterator[tuple[str, str]]:
    for name in filter(None, git(worktree, "ls-files", "-z", "--others", "--exclude-standard").split("\0")):
        yield f"path {name}", name
        if (worktree / name).is_file():
            yield from _numbered(worktree / name, name)


def tag_messages(repo: Path, tag: str | None, drafts: list[Path]) -> Iterator[tuple[str, str]]:
    if tag:
        body = git(repo, "cat-file", "tag", tag).partition("\n\n")[2]
        yield from ((f"tag {tag}", line) for line in body.splitlines())
    for draft in drafts:
        yield from _numbered(draft)


def identities(repo: Path, span: str, tag: str | None) -> dict[str, str]:
    """Each name and e-mail published by the range (and the tag), with where it first appears."""
    found: dict[str, str] = {}
    for line in git(repo, "log", "--format=%h%x00%an <%ae>%x00%cn <%ce>", span).splitlines():
        sha, *people = line.split(_FIELD)
        for person in people:
            found.setdefault(person, f"commit {sha}")
    if tag:
        tagger = re.search(r"^tagger (.+?>)", git(repo, "cat-file", "tag", tag), re.M)
        if tagger:
            found.setdefault(tagger.group(1), f"tag {tag}")
    return found


def published_lines(repo: Path, base: str, texts: set[str]) -> set[str]:
    """Which of these stripped lines already appear in the tree of ``base``."""
    # git grep cannot take a minified bundle's line as a pattern; such a line is never suppressed.
    wanted = {text for text in texts if text and len(text) <= LOOKUP_MAX}
    if not wanted:
        return set()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as handle:
        handle.write("\n".join(sorted(wanted)) + "\n")
    try:
        found = subprocess.run(["git", "-C", str(repo), "grep", "-h", "-I", "-F", "--no-color", "-f", handle.name,
                                base, "--", "."], capture_output=True, check=False, text=True, encoding="utf-8",
                               errors="replace")
    finally:
        Path(handle.name).unlink()
    if found.returncode not in (0, 1):  # 1: no line matched
        raise RuntimeError(f"git grep in {base}: {found.stderr.strip()}")
    return {line.strip() for line in found.stdout.splitlines()} & wanted


def scan(repo: Path, base: str, head: str, words: Words, *, worktree: Path | None = None, tag: str | None = None,
         message_drafts: tuple[Path, ...] = (), tag_drafts: tuple[Path, ...] = ()) -> dict:
    span = f"{base}..{head}"
    hits = list(_scan("1", messages(repo, span, list(message_drafts)), words))
    # One report per term, file and line: a merge diffed against its parents repeats its branch's lines.
    patch_hits = list({(hit.term, hit.where.split(" (")[0], hit.text): hit
                       for hit in reversed(list(_scan("2", patches(repo, span, worktree), words)))}.values())[::-1]
    shipped = published_lines(repo, base, {hit.text.strip() for hit in patch_hits})
    hits += [hit for hit in patch_hits if hit.text.strip() not in shipped]
    old_paths = set(git(repo, "ls-tree", "-r", "--name-only", base).splitlines())
    hits += [hit for hit in _scan("3", paths(repo, span), words) if hit.text not in old_paths]
    if worktree is not None:
        hits += list(_scan("4", untracked(worktree), words))
    hits += list(_scan("5", tag_messages(repo, tag, list(tag_drafts)), words))
    people = identities(repo, span, tag)
    known = set(git(repo, "log", "--format=%an <%ae>%n%cn <%ce>", base).splitlines())
    hits += [hit for hit in _scan("6", ((where, who) for who, where in people.items()), words)
             if hit.text not in known]
    unique = list(dict.fromkeys(hits))
    return {"base": base, "head": head, "terms": words.size, "private_doc_names": words.private_docs,
            "hits": [hit._asdict() for hit in unique],
            "new_identities": sorted(who for who in people if who not in known)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--words", type=Path, required=True, help="word list file, kept outside the repository")
    parser.add_argument("--base", required=True, help="previous release (tag or commit)")
    parser.add_argument("--head", default="HEAD", help="release candidate (default HEAD)")
    parser.add_argument("--repo", type=Path, default=ROOT, help="repository to read history from (default: this one)")
    parser.add_argument("--worktree", type=Path, help="also scan its uncommitted changes and untracked files")
    parser.add_argument("--private-docs-from", type=Path, help="checkout whose ignored docs/ names are private")
    parser.add_argument("--tag", help="annotated tag whose message and tagger to scan")
    parser.add_argument("--message", type=Path, action="append", default=[], help="commit message draft (kind 1)")
    parser.add_argument("--tag-message", type=Path, action="append", default=[], help="tag message draft (kind 5)")
    parser.add_argument("--json", type=Path, help="write the result as JSON")
    args = parser.parse_args()
    if not args.words.is_file():
        print(f"✗ 没有词表 {args.words}：公开面扫描不能当作零命中")
        return 2
    words = load_words(args.words, args.private_docs_from or args.repo)
    result = scan(args.repo, args.base, args.head, words, worktree=args.worktree, tag=args.tag,
                  message_drafts=tuple(args.message), tag_drafts=tuple(args.tag_message))
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"词表 {result['terms']} 条（其中未入库文档名 {result['private_doc_names']} 条），"
          f"范围 {args.base}..{args.head}")
    for hit in result["hits"]:
        print(f"  [{hit['kind']} {KINDS[hit['kind']]}] {hit['term']} @ {hit['where']}: {hit['text'][:160]}")
    for who in result["new_identities"]:
        print(f"  [6 identity] 首次公开的身份：{who}")
    counts = {KINDS[k]: sum(h["kind"] == k for h in result["hits"]) for k in KINDS}
    print(f"命中 {len(result['hits'])} 处：{counts}；首次公开的身份 {len(result['new_identities'])} 个")
    return 1 if result["hits"] else 0


if __name__ == "__main__":
    sys.exit(main())
