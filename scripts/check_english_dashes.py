#!/usr/bin/env python3
"""I29 and I29b: English text does not use em dashes.

usage: check_english_dashes.py dashboard|docs

``dashboard`` (I29) scans the Dashboard's English copy, en.ts. ``docs`` (I29b) scans
README.md and the English guides split out of it (docs/) whole, and CHANGELOG.md from
the top down to the 1.18.2 section: that section and the older ones keep their text as
published, since the release check compares each with its GitHub Release body byte for byte.

No exceptions: missing-data markers use "-" too. Raw characters and TypeScript
Unicode escapes are checked; composed runtime strings are not. Chinese text is out
of scope. An unreadable or empty scope fails, so a scan that stops working cannot
pass.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = Path("dashboard/src/i18n/en.ts")
README = Path("README.md")
GUIDES = tuple(Path(f"docs/{name}.md") for name in
               ("installation", "features", "dashboard", "usage", "mcp-tools", "technical-reference"))
CHANGELOG = Path("CHANGELOG.md")
# The newest version whose CHANGELOG text was published before this check existed.
FROZEN_FROM = (1, 18, 2)
PATTERN = re.compile("\u2014" + r"|\\u2014|\\u\{0*2014\}", re.IGNORECASE)
_VERSION_HEADING = re.compile(r"^## \[(\d+)\.(\d+)\.(\d+)\]")


def _read(root: Path, source: Path) -> tuple[str, list[str]]:
    """The file's text, or no text and the reason it cannot be checked."""
    try:
        text = (root / source).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return "", [f"{source}: 无法读取: {exc}"]
    if not text.strip():
        return "", [f"{source}: 文件为空，不能视为检查通过"]
    return text, []


def _changelog_scope(text: str) -> tuple[list[str], list[str]]:
    """The CHANGELOG lines above the first frozen version section."""
    lines = text.splitlines()
    for number, line in enumerate(lines):
        match = _VERSION_HEADING.match(line)
        if match and tuple(int(part) for part in match.groups()) <= FROZEN_FROM:
            if not any(earlier.startswith("## [") for earlier in lines[:number]):
                return [], [f"{CHANGELOG}: {line.strip()} 之前没有待查的版本段"]
            return lines[:number], []
    return [], [f"{CHANGELOG}: 找不到 {'.'.join(map(str, FROZEN_FROM))} 或更早的版本段，无法确定检查范围"]


def _scopes(root: Path, name: str) -> tuple[list[tuple[Path, list[str]]], list[str]]:
    if name == "dashboard":
        text, problems = _read(root, DASHBOARD)
        return ([(DASHBOARD, text.splitlines())] if text else []), problems
    scopes, problems = [], []
    for source in (README, *GUIDES):
        text, unreadable = _read(root, source)
        problems += unreadable
        if text:
            scopes.append((source, text.splitlines()))
    text, unreadable = _read(root, CHANGELOG)
    problems += unreadable
    if text:
        lines, unscoped = _changelog_scope(text)
        problems += unscoped
        if lines:
            scopes.append((CHANGELOG, lines))
    return scopes, problems


def check(root: Path, name: str) -> list[str]:
    scopes, problems = _scopes(root, name)
    for source, lines in scopes:
        problems += [f"{source}:{number}: {line.strip()}"
                     for number, line in enumerate(lines, 1) if PATTERN.search(line)]
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("dashboard", "docs"):
        print(__doc__.splitlines()[2], file=sys.stderr)
        return 2
    problems = check(ROOT, argv[0])
    if problems:
        print("\n".join(problems))
        return 1
    if argv[0] == "dashboard":
        print(f"{DASHBOARD}: 无 em dash（无例外）")
    else:
        frozen = ".".join(map(str, FROZEN_FROM))
        print(f"{README} 与 {len(GUIDES)} 份英文指南全文、{CHANGELOG} {frozen} 之前的段: 无 em dash（无例外）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
