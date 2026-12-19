"""Commits whose message names no task: a hint, never a gate (invariant I40, release step "收尾对账").

A task is named by the first 8 hex characters of its id, standing alone. A commit id
of 8 hex characters reads the same, so a match is only a hint that a task is named;
the release reconciliation (scripts/release_reconcile.py) checks the matches against
the task wall. Exempt, because they have no task by nature: merge commits, and subjects
that start with ``release:`` or ``chore:`` (a scope in parentheses allowed). Outside
contributions and documentation commits are listed like any other: the hint stops nobody.

Usage (in the repository):
    python3 scripts/commit_task_ids.py                # commits no remote-tracking branch has
    python3 scripts/commit_task_ids.py <revision range>   # e.g. v1.18.2..<frozen sha>

Prints ``<short sha> <subject>`` for each commit without a task. Exit status: 0 none,
1 some listed, 2 could not tell (not a repository, a bad range, no remote-tracking branch).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

TASK_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])")
EXEMPT_SUBJECT = re.compile(r"^(?:release|chore)(?:\([^)]*\))?!?:")
FIELD, RECORD = "\x1f", "\x1e"


class Commit(NamedTuple):
    sha: str
    subject: str
    message: str


class GitError(Exception):
    pass


def task_ids(message: str) -> list[str]:
    """The 8-hex tokens of a message, first occurrence order."""
    return list(dict.fromkeys(TASK_ID.findall(message)))


def exempt(subject: str) -> bool:
    return EXEMPT_SUBJECT.match(subject) is not None


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} exited {result.returncode}")
    return result.stdout


def commits(repo: Path, revisions: list[str]) -> list[Commit]:
    """The non-merge commits of ``git log <revisions>``, newest first."""
    out = git(repo, "log", "--no-merges", f"--format=%H{FIELD}%B{RECORD}", *revisions, "--")
    found = []
    for record in out.split(RECORD):
        record = record.strip("\n")
        if record:
            sha, message = record.split(FIELD, 1)
            found.append(Commit(sha, message.split("\n", 1)[0], message))
    return found


def without_task(found: list[Commit]) -> list[Commit]:
    return [commit for commit in found if not exempt(commit.subject) and not task_ids(commit.message)]


def unpushed(repo: Path) -> list[str]:
    """Revisions of the commits no remote-tracking branch has. Without any remote-tracking
    branch every commit would count, so that is an error rather than the whole history."""
    if not git(repo, "for-each-ref", "--count=1", "refs/remotes").strip():
        raise GitError("no remote-tracking branch: cannot tell which commits are not pushed")
    return ["HEAD", "--not", "--remotes"]


def main(argv: list[str]) -> int:
    if len(argv) > 2 or (len(argv) == 2 and argv[1].startswith("-")):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        repo = Path.cwd()
        revisions = [argv[1]] if len(argv) == 2 else unpushed(repo)
        missing = without_task(commits(repo, revisions))
    except GitError as exc:
        print(exc, file=sys.stderr)
        return 2
    for commit in missing:
        print(f"{commit.sha[:8]} {commit.subject}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
