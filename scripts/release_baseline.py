#!/usr/bin/env python3
"""Which interface and schema generations a published release carries, and whether the
candidate still honours them.

scripts/released_generations.json records the last published release and the interface
generation (API_CONTRACT) and schema generation it shipped. I44 and I42 compare the code
with the last *recorded* shape; they cannot tell whether that generation was published.
Whether a generation may stay as it is depends on that: a change older clients cannot
handle needs a new generation only when the old one reached users.

    python3 scripts/release_baseline.py --previous v1.18.2 [--candidate REV] [--repo DIR]
    python3 scripts/release_baseline.py --advance 1.19.0 [--repo DIR]   # after the push

The check fails when the baseline was not advanced to the previous release, when the
candidate's interface generation is lower than the published one, or when it is the same
and the recorded interface shape has a breaking change against the published release's.
A schema digest that moved while the schema generation stayed is listed as a fact: I42
recorded why, and the rehearsal judges it.
Exit: 0 in step, 1 out of step, 2 usage error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "scripts/released_generations.json"
_spec = importlib.util.spec_from_file_location("release_facts", ROOT / "scripts" / "release_facts.py")
_facts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_facts)


def check(repo: _facts.Repo, previous: str, candidate: str) -> tuple[list[str], list[str]]:
    """(failures, facts) of the candidate against the published generations."""
    text = repo.show(candidate, BASELINE)
    if text is None:
        return [f"{candidate} 里没有 {BASELINE}"], []
    baseline = json.loads(text)
    released = baseline["released_version"]
    if released != previous.removeprefix("v"):
        return [f"基线停在 {released}，上一版是 {previous}：上一版发布后没有推进（--advance）"], []
    now = _facts.generations(repo, candidate)
    failures, facts = [], []
    published = baseline.get("api_contract")
    if published is None:
        facts.append(f"{released} 没有发布接口代号：本版发布的第 {now['api_contract']} 代是第一份")
    elif (now["api_contract"] or 0) < published:
        failures.append(f"接口代号 {now['api_contract']} 低于已发布的第 {published} 代")
    elif now["api_contract"] == published:
        breaks = _facts.contract_breaks(repo, f"v{released}", candidate)
        if breaks:
            failures.append(f"相对已发布的 v{released}（第 {published} 代）有 {len(breaks)} 处不兼容改动，"
                            "接口代号没抬：\n" + "\n".join(f"  {line}" for line in breaks[:40]))
    shipped = baseline.get("schema_generation")
    if shipped is not None and now["schema_generation"] == shipped:
        old = _facts.generations(repo, f"v{released}")
        if old["schema_digest"] != now["schema_digest"]:
            reason = json.loads(repo.show(candidate, "scripts/schema_generation.json") or "{}").get("reason", "")
            facts.append(f"迁移相关代码自 v{released} 起变了，结构代号保持第 {shipped} 代；I42 记录的理由：{reason}")
    return failures, facts


def advance(repo: _facts.Repo, version: str) -> dict:
    """The baseline for a release just published, read from its tag."""
    tag = f"v{version.removeprefix('v')}"
    if repo.git("rev-parse", "--verify", f"{tag}^{{commit}}").returncode != 0:
        raise ValueError(f"没有 tag {tag}")
    gens = _facts.generations(repo, tag)
    current = json.loads((repo.path / BASELINE).read_text(encoding="utf-8"))
    return {**current, "released_version": tag[1:], "api_contract": gens["api_contract"],
            "schema_generation": gens["schema_generation"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--previous", help="the previous release's tag: check the candidate against it")
    action.add_argument("--advance", metavar="VERSION", help="record VERSION's tag as the published baseline")
    parser.add_argument("--candidate", default="HEAD", help="candidate commit (default HEAD)")
    parser.add_argument("--repo", type=Path, default=ROOT, help="repository (default: this one)")
    args = parser.parse_args()
    repo = _facts.Repo(args.repo)
    if args.advance:
        try:
            data = advance(repo, args.advance)
        except ValueError as exc:
            print(f"✗ {exc}")
            return 1
        (args.repo / BASELINE).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已推进：{data['released_version']} 发布了接口第 {data['api_contract']} 代、结构第 "
              f"{data['schema_generation']} 代")
        return 0
    failures, facts = check(repo, args.previous, args.candidate)
    for line in facts:
        print(f"  事实：{line}")
    for line in failures:
        print(f"✗ {line}")
    if not failures:
        print("✓ 候选与已发布的代号基线一致")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
