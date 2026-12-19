"""Can the gate's verdict on a candidate commit stand for the frozen one? (release step "证据复用")

The gate (the full run, and the full CI matrix for a release that cannot be undone) ran
on a candidate; the frozen commit differs from it. The verdict carries over only when
every difference is a file on the list below, decided by this script rather than by the
person who wants to reuse the verdict (maintainer's governance ruling of 12-08, item 16).

A file is listed only when every reader of it (code, test, workflow) behaves the same on
every platform and runs on the frozen commit on this machine anyway, so the matrix's
platforms cannot see the change. Each entry names its readers. Never listed:
- the five version files of I2, and any changed line of a listed file that holds either
  commit's version number;
- tests, except the one that only pins the release checklist's text;
- files the asset ledger covers (plugin/skills, plugin/commands, plugin/loop.md), and so
  the ledger itself: none is listed yet, so a ledger difference is always outside. Listing
  one means checking, in the same change, that the ledger moved only for it and that I36b
  passes on the frozen commit.

Usage: python3 scripts/release_evidence.py <candidate> <frozen>   (in the repository)
Exit status: 0 the verdict carries over; 1 it does not (rerun the affected gates on the
frozen commit, or the user accepts the difference for this release, after the other
model's reviewer has looked at it); 2 git error.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import NamedTuple


class Entry(NamedTuple):
    readers: tuple[str, ...]
    why: str


# The release checklist's five files (.claude/skills/os-release/) share their readers.
CHECKLIST = Entry(
    ("tests/unit/test_os_release_skill.py", "tests/unit/test_release_step_names.py"),
    "the tests that pin the checklist's text and the step names cited elsewhere read it as UTF-8 text; "
    "I27 and I30 scan it as text, like every Markdown file under .claude/")

# path -> who reads it, and why that is the same on every platform.
WHITELIST: dict[str, Entry] = {
    "README.md": Entry(
        ("pyproject.toml", "scripts/check_readme_numbers.sh", "scripts/check_hook_surface.py",
         "scripts/check_sdist_contents.py", "tests/unit/test_readme_rule_count.py"),
        "package metadata reads it as UTF-8 text; I6 and I8 compare its numbers to the code; the sdist "
        "check only needs it present"),
    "README.zh-CN.md": Entry(
        ("scripts/check_readme_numbers.sh", "scripts/check_hook_surface.py", "scripts/check_sdist_contents.py",
         "tests/unit/test_readme_rule_count.py"),
        "the same checks as README.md, as UTF-8 text"),
    "CHANGELOG.md": Entry(
        ("scripts/release_notes.py", "scripts/check_changelog_mirror.py"),
        "release_notes.py slices it as UTF-8 text, on the frozen worktree at release step '打 tag' "
        "and in the Release workflow; "
        "I45 compares its section structure with the Chinese one, as UTF-8 text"),
    "CHANGELOG.zh-CN.md": Entry(
        ("scripts/check_changelog_mirror.py",), "only I45 reads it, comparing its section structure as UTF-8 text"),
    ".claude/skills/os-release/SKILL.md": CHECKLIST,
    ".claude/skills/os-release/judgments.md": CHECKLIST,
    ".claude/skills/os-release/conditional.md": CHECKLIST,
    ".claude/skills/os-release/failures.md": CHECKLIST,
    ".claude/skills/os-release/rationale.md": CHECKLIST,
    "tests/unit/test_os_release_skill.py": Entry(
        (), "the test that only pins the checklist's text; it runs in the full run of the frozen commit"),
}
VERSION_FILES = ("pyproject.toml", "src/aiteam/__init__.py", "plugin/.claude-plugin/plugin.json",
                 "plugin/.claude-plugin/marketplace.json", ".claude-plugin/marketplace.json")
ASSET_LEDGER = "plugin/config/asset-ledger.json"
VERSION = re.compile(r'^version = "([^"]+)"', re.M)


class Difference(NamedTuple):
    status: str
    path: str
    outside: str  # why it is not on the list; empty when it is


class GitError(Exception):
    pass


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} exited {result.returncode}")
    return result.stdout


def version_at(commit: str) -> str | None:
    match = VERSION.search(git("show", f"{commit}:pyproject.toml"))
    return match.group(1) if match else None


def changed_lines(candidate: str, frozen: str, path: str) -> list[str]:
    diff = git("diff", "-U0", "--no-renames", candidate, frozen, "--", path)
    return [line[1:] for line in diff.splitlines()
            if line[:1] in "+-" and not line.startswith(("+++", "---"))]


def classify(candidate: str, frozen: str) -> list[Difference]:
    versions = {v for v in (version_at(candidate), version_at(frozen)) if v}
    found = []
    for line in git("diff", "--name-status", "--no-renames", candidate, frozen).splitlines():
        status, path = line.split("\t", 1)
        if path not in WHITELIST:
            outside = "asset ledger" if path == ASSET_LEDGER else "not on the list"
        elif any(version in text for text in changed_lines(candidate, frozen, path) for version in versions):
            outside = "a version number changed"
        else:
            outside = ""
        found.append(Difference(status, path, outside))
    return found


def report(candidate: str, frozen: str, differences: list[Difference]) -> str:
    lines = [f"candidate {candidate}", f"frozen    {frozen}", f"{len(differences)} paths differ:"]
    for diff in differences:
        if diff.outside:
            lines.append(f"  outside  {diff.status} {diff.path} ({diff.outside})")
        else:
            readers = ", ".join(WHITELIST[diff.path].readers) or "none"
            lines.append(f"  listed   {diff.status} {diff.path} (readers: {readers})")
    if any(diff.outside for diff in differences):
        lines.append("verdict: does NOT carry over. Rerun the affected gates on the frozen commit, or the user "
                     "accepts the difference for this release after the other model's reviewer has looked at it.")
    else:
        lines.append("verdict: carries over. Record both commits and this list, each environment's result apart.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        candidate, frozen = (git("rev-parse", "--verify", f"{ref}^{{commit}}").strip() for ref in argv[1:])
        differences = classify(candidate, frozen)
    except GitError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(report(candidate, frozen, differences))
    return 1 if any(diff.outside for diff in differences) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
