#!/usr/bin/env python3
"""I45: the Chinese CHANGELOG mirrors the English one, section for section.

The maintainer ruled on 2026-07-30 that CHANGELOG.zh-CN.md is a full translation of
CHANGELOG.md, not a summary. It once went six releases without an update (1.10.0 to
1.11.1) because nothing compared the two. Meaning cannot be compared offline; structure
can, and a translation that skipped a release, a subsection or an entry shows there:

  * the same version sections in the same order (the unreleased one is "[Unreleased]"
    in English and "[未发布]" in Chinese);
  * the same date on each version heading;
  * in each section, the same subsections in the same order, each with the same number
    of top-level entries.

Whether the entries say the same thing is a judgment of the release rehearsal.

Usage: python3 scripts/check_changelog_mirror.py [--root DIR]
Exit: 0 = the two mirror each other, 1 = they differ (each difference is listed).
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("_release_notes_for_mirror",
                                               Path(__file__).with_name("release_notes.py"))
_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_notes)

ENGLISH, CHINESE = "CHANGELOG.md", "CHANGELOG.zh-CN.md"
UNRELEASED = {"Unreleased": "未发布"}
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ENTRY = re.compile(r"^[-*] ", re.M)


class Section(NamedTuple):
    name: str
    date: str | None
    entries: tuple[int, ...]  # top-level entries under each "### " subsection, in order; [0] before the first


def sections(text: str) -> list[Section]:
    """Every version section of a CHANGELOG, newest first, in the shape compared."""
    found = []
    for name in _notes.known_versions(text):
        heading = re.search(rf"^## \[{re.escape(name)}\][^\n]*", text, re.M).group(0)
        date = _DATE.search(heading)
        parts = re.split(r"^### [^\n]*\n", _notes.extract_section(text, name), flags=re.M)
        found.append(Section(name, date.group(0) if date else None, tuple(len(_ENTRY.findall(p)) for p in parts)))
    return found


def differences(english: list[Section], chinese: list[Section]) -> list[str]:
    """What keeps the Chinese CHANGELOG from mirroring the English one; empty when it does."""
    names = [UNRELEASED.get(section.name, section.name) for section in english]
    if names != [section.name for section in chinese]:
        missing = [name for name in names if name not in {section.name for section in chinese}]
        extra = [section.name for section in chinese if section.name not in names]
        return [f"版本段不同：中文缺 {missing or '无'}，中文多 {extra or '无'}"
                + ("" if missing or extra else "，顺序不同")]
    found = []
    for en, zh in zip(english, chinese, strict=True):
        if en.date != zh.date:
            found.append(f"[{en.name}] 日期不同：英文 {en.date}，中文 {zh.date}")
        if en.entries != zh.entries:
            found.append(f"[{en.name}] 小节或条目数不同：英文 {list(en.entries)}，中文 {list(zh.entries)}"
                         "（第一项是首个小节之前的条目，之后每个 ### 小节一项）")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    args = parser.parse_args()
    english = sections((args.root / ENGLISH).read_text(encoding="utf-8"))
    chinese = sections((args.root / CHINESE).read_text(encoding="utf-8"))
    found = differences(english, chinese)
    for line in found:
        print(f"  {line}")
    if found:
        print(f"{CHINESE} 没有镜像 {ENGLISH}：补译缺的版本段、小节与条目")
        return 1
    print(f"中英 CHANGELOG 互为镜像：{len(english)} 个版本段，日期、小节与条目数一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
