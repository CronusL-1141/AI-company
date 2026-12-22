#!/usr/bin/env python3
"""I47: the preset dictionaries of compressed text are only ever added to.

A text stored compressed (aiteam.compressed_text) names the dictionary it was made with
by its id, and can be read back only with the very same bytes. Changing, renumbering or
removing one makes every stored text made with it unreadable, and nothing else holds
that text. scripts/compressed_text_dictionaries.json records the digest of each one;
this check fails when

  * a dictionary in the code differs from its record, or a recorded one is gone from it;
  * a dictionary has no record yet: record it, together with the code that adds it;
  * the record itself lost or changed an entry it held in any commit reachable from HEAD
    (a shallow clone checks the commits it has).

Usage: python3 scripts/check_compressed_text.py [--record]
  --record  add the dictionaries that have no record yet; never changes an entry.
Exit: 0 = in step (or recorded), 1 = any does not hold.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = Path("scripts") / "compressed_text_dictionaries.json"
sys.path.insert(0, str(ROOT / "src"))

from aiteam.compressed_text import DICTIONARIES  # noqa: E402


def code_digests() -> dict[str, str]:
    return {str(number): hashlib.sha256(content).hexdigest() for number, content in sorted(DICTIONARIES.items())}


def committed_records(root: Path) -> list[dict[str, str]]:
    """The record as each commit reachable from HEAD that touched it has it; none outside a repository."""
    commits = _git(root, "log", "--format=%H", "--", RECORD.as_posix()).split()
    texts = [_git(root, "show", f"{commit}:{RECORD.as_posix()}") for commit in commits]
    return [json.loads(text) for text in texts if text]


def _git(root: Path, *args: str) -> str:
    """What git prints; empty where it cannot answer (no repository, a commit without the file)."""
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return done.stdout if done.returncode == 0 else ""


def verdict(code: dict[str, str], record: dict[str, str], committed: list[dict[str, str]]) -> list[str]:
    """What does not hold between the code, its record and the record's own past; empty when all does."""
    problems = []
    for number, digest in record.items():
        if number not in code:
            problems.append(f"字典 {number} 从代码里消失了：用它压缩的内容再也读不出来，放回原样")
        elif code[number] != digest:
            problems.append(f"字典 {number} 的内容变了：用它压缩的内容再也读不出来，放回原样，新内容用新编号")
    problems += [f"字典 {number} 还没有记录：python3 scripts/check_compressed_text.py --record"
                 for number in code if number not in record]
    lost = {number for past in committed for number, digest in past.items() if record.get(number) != digest}
    problems += [f"记录里字典 {number} 的摘要被改过或删掉了：{RECORD.as_posix()} 只增不改" for number in sorted(lost)]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--record", action="store_true", help="add the dictionaries that have no record yet")
    args = parser.parse_args(argv)
    code, path = code_digests(), ROOT / RECORD
    record = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if args.record:
        record = {**code, **record}
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    problems = verdict(code, record, committed_records(ROOT))
    if problems:
        print("\n".join(f"❌ {problem}" for problem in problems))
        return 1
    print(f"{len(code)} 个压缩字典与记录一致，记录只增不改")
    return 0


if __name__ == "__main__":
    sys.exit(main())
