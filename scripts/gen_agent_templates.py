#!/usr/bin/env python3
"""Regenerate the shipped agent templates and the template ledger.

1. ``plugin/agents/<name>.md`` = default composition of
   ``plugin/agent-templates/<name>.md`` (``aiteam.services.agent_compose``), and
   ``plugin/harness/codex/agents/<name>.toml`` = the same composition as a Codex
   role file, which the Codex adapter installs.
2. ``plugin/config/agent-template-ledger.json`` = every version (sha256) of every
   ``plugin/agents/*.md`` the OS ever shipped, split into ``active`` (still
   shipped) and ``retired``. The installer uses it to tell an untouched copy of
   OS bytes, which it may refresh or remove, from a file the user wrote or edited,
   which it must keep.

The ledger only grows, and records only versions that were committed or are in
the working tree now: it is the union of the ledger committed at git HEAD, every
version in the history reachable from HEAD or shipped by a release tag, and the
current files. The working
tree's own ledger is not an input, so versions that existed only between two runs
are not kept. A shallow clone still keeps every version the committed ledger has
(the history scan is skipped with a notice), but refuses to write the first ledger
(HEAD has none yet): without the history it would lose the retired templates'
versions. A source archive without git starts from the ledger file it ships,
which is the committed one.

Run after editing a template source or any file in plugin/agents; I35 and I36
(scripts/check_agent_templates.py) fail until it has been run.
Usage: python3 scripts/gen_agent_templates.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

sys.path.insert(0, str(ROOT / "scripts"))

from check_agent_templates import (  # noqa: E402
    SHIPPED_PREFIX,
    blob_digests,
    committed_text,
    git,
    in_own_git,
    release_tags,
    shipped_blobs,
)

from aiteam.services import agent_template_ledger as ledgers  # noqa: E402
from aiteam.services.agent_compose import ComposeError, distribution, load_templates  # noqa: E402

SOURCES = ROOT / "plugin" / "agent-templates"
SHIPPED = ROOT / "plugin" / "agents"
LEDGER = ROOT / ledgers.LEDGER_RELATIVE


def history_versions() -> dict[str, set[str]] | None:
    """{file name: sha256 of every version} of plugin/agents/*.md in the history of HEAD and the release tags.

    None when the history cannot be read (a shallow clone, or no git at all).
    """
    if not in_own_git(ROOT):
        print("[WARN] 不在本仓库自己的 git 里（源码包，或解在别人的仓库里）：跳过历史扫描，只合并随包的账本与当前文件")
        return None
    try:
        if git(ROOT, "rev-parse", "--is-shallow-repository").strip() == b"true":
            print("[WARN] 浅克隆：跳过 git 历史扫描，只合并已提交的账本与当前文件")
            return None
        revisions = git(ROOT, "rev-list", "HEAD", "--", SHIPPED_PREFIX).decode("ascii").split()
        trees = [shipped_blobs(ROOT, revision) for revision in revisions + release_tags(ROOT)]
        digests = blob_digests(ROOT, (blob for tree in trees for blob in tree.values()))
    except (OSError, subprocess.CalledProcessError):
        print("[WARN] 没有 git 历史：跳过扫描，只合并随包的账本与当前文件")
        return None
    versions: dict[str, set[str]] = {}
    for tree in trees:
        for name, blob in tree.items():
            versions.setdefault(name, set()).add(digests[blob])
    return versions


def regenerate_shipped() -> list[str]:
    """Write every shipped file of the template sources: plugin/agents and the Codex role files."""
    sources, _registry = load_templates(SOURCES)
    written = []
    for target, text in distribution(sources, SHIPPED.parent).items():
        data = text.encode("utf-8")
        if not target.is_file() or target.read_bytes() != data:  # bytes: a CRLF copy is drift too
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(target.name)
    return written


class LedgerError(Exception):
    """The ledger cannot be generated here without losing versions."""


def _base_versions() -> tuple[dict[str, set[str]], bool]:
    """({file name: versions} the new ledger must keep, whether this is the first ledger in a git repo)."""
    committed = committed_text(ROOT, LEDGER)
    if committed is None:
        if in_own_git(ROOT):
            return {}, True  # first ledger: HEAD has none yet, the history scan supplies the versions
        if not LEDGER.is_file():
            return {}, False
        committed = LEDGER.read_text(encoding="utf-8")  # source archive: this file is the committed one
    return ledgers.parse(committed).all_versions(), False


def regenerate_ledger() -> ledgers.Ledger:
    current = {p.name: ledgers.file_sha256(p) for p in sorted(SHIPPED.glob("*.md"))}
    versions, first = _base_versions()
    history = history_versions()
    if first and history is None:
        raise LedgerError("HEAD 里还没有账本，这里又读不到 git 历史（浅克隆）：生成出来会丢掉退役模板的版本。"
                          "请在完整克隆里生成首份账本")
    for name, hashes in (history or {}).items():
        versions.setdefault(name, set()).update(hashes)
    for name, digest in current.items():
        versions.setdefault(name, set()).add(digest)
    ledger = ledgers.build(versions, set(current))
    LEDGER.write_text(ledgers.dumps(ledger), encoding="utf-8")
    return ledger


def main() -> int:
    try:
        written = regenerate_shipped()
    except ComposeError as exc:
        print("\n".join(f"[ERROR] {p}" for p in exc.problems))
        return 1
    print(f"[OK] 分发版：{len(written)} 份重新生成 {written}" if written else "[OK] 分发版已是最新")
    try:
        ledger = regenerate_ledger()
    except LedgerError as exc:
        print(f"[ERROR] {exc}")
        return 1
    count = sum(len(v) for v in ledger.all_versions().values())
    print(f"[OK] 账本：在发 {len(ledger.active)} 份、退役 {len(ledger.retired)} 份、共 {count} 个版本")
    return 0


if __name__ == "__main__":
    sys.exit(main())
