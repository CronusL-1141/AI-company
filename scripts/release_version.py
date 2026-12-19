#!/usr/bin/env python3
"""Set the release version in the five files I2 keeps in lockstep (release step "版本号").

    python3 scripts/release_version.py 1.19.0 [--root DIR]

Each file changes in one place only, the place I2 reads; everything else in it stays
byte for byte (the root marketplace's own "1.0.0" is not the package version). All five
must agree before (I2 green) and each must hold the old version exactly once where I2
reads it; otherwise nothing is written. The README announcement lines are written by a
person and checked by I6, not here.

Exit: 0 written (or already at that version), 1 refused (nothing written), 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"\d+\.\d+\.\d+")
# file -> pattern of the one place I2 reads the version; {v} is the escaped version.
SITES = {
    "pyproject.toml": r'(?m)^version = "{v}"',
    "src/aiteam/__init__.py": r'__version__ = "{v}"',
    "plugin/.claude-plugin/plugin.json": r'"version": "{v}"',
    "plugin/.claude-plugin/marketplace.json": r'"version": "{v}"',
    ".claude-plugin/marketplace.json": r'"version": "{v}"',
}


def current_version(root: Path) -> dict[str, str]:
    """What each of the five files says, read the way I2 reads it."""
    found = {}
    for relative in SITES:
        text = (root / relative).read_text(encoding="utf-8")
        if relative.endswith(".json"):
            data = json.loads(text)
            plugins = data.get("plugins") or []
            found[relative] = (plugins[0].get("version") if plugins else data.get("version")) or "?"
        else:
            match = re.search(SITES[relative].format(v=r'([^"]+)'), text)
            found[relative] = match.group(1) if match else "?"
    return found


def bumped(root: Path, new: str) -> dict[str, str]:
    """The five files' new text (raises ValueError, naming the file, when one cannot be changed safely)."""
    versions = current_version(root)
    if len(set(versions.values())) != 1:
        raise ValueError("五处版本号本来就不一致（I2 红）：" + ", ".join(f"{k}={v}" for k, v in versions.items()))
    old = next(iter(versions.values()))
    texts = {}
    for relative, pattern in SITES.items():
        text = (root / relative).read_text(encoding="utf-8")
        place = re.compile(pattern.format(v=re.escape(old)))
        hits = len(place.findall(text))
        if hits != 1:
            raise ValueError(f"{relative}: 旧版本号 {old} 在 I2 读取的位置出现 {hits} 次，应为 1 次")
        texts[relative] = place.sub(lambda m: m.group(0).replace(old, new), text)
    return texts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version", help="new version, x.y.z")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    args = parser.parse_args()
    new = args.version.removeprefix("v")
    if not SEMVER.fullmatch(new):
        parser.error(f"not a version: {args.version}")
    before = current_version(args.root)
    if set(before.values()) == {new}:
        print(f"五处已是 {new}，没有改动")
        return 0
    try:
        texts = bumped(args.root, new)
    except ValueError as exc:
        print(f"✗ 没有写任何文件：{exc}")
        return 1
    for relative, text in texts.items():
        (args.root / relative).write_text(text, encoding="utf-8")
    after = current_version(args.root)
    for relative in SITES:
        print(f"  {relative}: {before[relative]} -> {after[relative]}")
    if set(after.values()) != {new}:
        print("✗ 写完后五处不是同一个版本号")
        return 1
    print(f"✓ 五处版本号改为 {new}；README 两份公告行由人改（I6 核对）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
