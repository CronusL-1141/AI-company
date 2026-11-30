"""README rule-count claims are pinned to the served rule tables.

scripts/check_readme_numbers.sh item 7: every "N rules" / "N 条规则" claim in the
bilingual README equals the number of rules GET /api/system/rules serves. The
READMEs said "48+" against a measured 38 with nothing checking it.

Runs the real script against a scratch copy of the files it reads, so a drifted
README can be planted without touching the repo.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.api.routes.system import _ADVISORY_RULES, _AUTOMATED_RULES

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RULES = len(_AUTOMATED_RULES) + len(_ADVISORY_RULES)


@pytest.fixture()
def scratch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The real shell checker invokes python3. On macOS that name can resolve
    # to /usr/bin/python3 even when pytest uses the supported interpreter.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    root = tmp_path / "repo"
    for rel in (
        "scripts/check_readme_numbers.sh",
        "scripts/check_invariants.sh",
        "src/aiteam/__init__.py",
        "dashboard/src/App.tsx",
        "plugin/.claude-plugin/plugin.json",
        "plugin/README.md",
        "README.md",
        "README.zh-CN.md",
        "INSTALL.md",
        "INSTALL.zh-CN.md",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, root / rel)
    # The script imports the package from ./src and greps the tool modules.
    shutil.rmtree(root / "src")
    (root / "src").symlink_to(REPO_ROOT / "src", target_is_directory=True)
    return root


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(root / "scripts" / "check_readme_numbers.sh")],
        capture_output=True, text=True, cwd=root, timeout=120,
    )


def _plant(root: Path, name: str, line: str) -> None:
    path = root / name
    path.write_text(path.read_text(encoding="utf-8") + f"\n{line}\n", encoding="utf-8")


def test_real_readmes_match_the_rule_tables(scratch_repo):
    proc = _run(scratch_repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"规则 {RULES}" in proc.stdout


@pytest.mark.parametrize(
    ("name", "line"),
    [
        pytest.param("README.md", f"- Rule system: {RULES + 10}+ rules", id="en-inflated-plus"),
        pytest.param("README.md", f"| Rules | 4-layer defense ({RULES - 1} rules) |", id="en-stale"),
        pytest.param("README.md", f"- Rule system: {RULES}+ rules", id="en-plus-on-exact"),
        pytest.param("README.zh-CN.md", f"- 规则体系：{RULES + 10}+ 条规则", id="zh-inflated-plus"),
        pytest.param("README.zh-CN.md", f"| 规则 | 四层防线（{RULES - 1} 条规则）|", id="zh-stale"),
    ],
)
def test_drifted_rule_count_fails(scratch_repo, name, line):
    _plant(scratch_repo, name, line)
    proc = _run(scratch_repo)
    assert proc.returncode == 1, proc.stdout
    assert "规则数声明" in proc.stdout


@pytest.mark.parametrize(
    ("name", "line"),
    [
        pytest.param("README.md", "- Bootstrap compression (23 to 5 core rules)", id="en-top5"),
        pytest.param("README.zh-CN.md", "- 启动简报压缩（23 → 5 条核心规则）", id="zh-top5"),
    ],
)
def test_top5_mentions_are_not_rule_count_claims(scratch_repo, name, line):
    _plant(scratch_repo, name, line)
    proc = _run(scratch_repo)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    ("name", "original", "replacement"),
    [
        pytest.param("README.md", " = 30 tools", " = 29 tools", id="en-default-count"),
        pytest.param("README.zh-CN.md", " = 30 工具", " = 29 工具", id="zh-default-count"),
        pytest.param("README.md", "| task * | 9 |", "| task * | 8 |", id="en-task-count"),
        pytest.param("README.zh-CN.md", "| analytics | 4 |", "| analytics | 3 |", id="zh-analytics-count"),
        pytest.param(
            "README.md", "task,team,memory,infra,reports,notices", "task,team,memory,infra,reports",
            id="default-member-missing",
        ),
        pytest.param("README.zh-CN.md", "| notices * |", "| notices |", id="default-marker-missing"),
        pytest.param("README.md", "ecosystem.py, external_exec.py,", "ecosystem.py,", id="module-file-missing"),
        pytest.param("README.md", "19 capability-domain toolsets", "20 capability-domain toolsets", id="group-total"),
        pytest.param("README.zh-CN.md", "20 个工具模块", "19 个工具模块", id="module-total"),
    ],
)
def test_toolset_detail_drift_fails(scratch_repo, name, original, replacement):
    """Replay real stale claims without changing the registry or weakening its checks."""
    path = scratch_repo / name
    text = path.read_text(encoding="utf-8")
    assert original in text
    path.write_text(text.replace(original, replacement, 1), encoding="utf-8")
    proc = _run(scratch_repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "toolset" in proc.stdout


@pytest.mark.parametrize("doc, claim, label", [
    ("plugin/README.md", "8 agent templates", "plugin/README.md"),
    ("README.zh-CN.md", "8 个 Agent 模板中有 7 个声明最小权限", "README.zh-CN.md"),
], ids=["template-count-missing-in-plugin-readme", "least-privilege-missing-in-zh"])
def test_each_document_carries_its_own_template_claims(scratch_repo, doc, claim, label):
    """One document's claim must not cover for another document that lost its own."""
    path = scratch_repo / doc
    text = path.read_text(encoding="utf-8")
    assert claim in text
    path.write_text(text.replace(claim, "agent templates"), encoding="utf-8")
    proc = _run(scratch_repo)
    assert proc.returncode == 1, proc.stdout
    assert label in proc.stdout, proc.stdout
