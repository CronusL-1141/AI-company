"""README rule-count claims are pinned to the served rule tables.

scripts/check_readme_numbers.sh item 7: every "N rules" / "N 条规则" claim in the
bilingual README equals the number of rules GET /api/system/rules serves. The
READMEs said "48+" against a measured 38 with nothing checking it.

Runs the real script against a scratch copy of the files it reads, so a drifted
README can be planted without touching the repo. The script measures the code
(seconds of imports), then compares the documents with the measurements. Planting
drift in a document leaves the measurements as they were, so most tests take them
once per module from the script's own first half and run only its comparison; a
few run the whole script end to end.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import python_launcher

from aiteam import __version__
from aiteam.api.routes.system import _ADVISORY_RULES, _AUTOMATED_RULES

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RULES = len(_AUTOMATED_RULES) + len(_ADVISORY_RULES)


CHECKER = "scripts/check_readme_numbers.sh"
GUIDES = tuple(f"docs/{name}{ext}" for name in
               ("installation", "features", "dashboard", "usage", "mcp-tools", "technical-reference")
               for ext in (".md", ".zh-CN.md"))
# The files the checker reads, copied so a test can plant drift in them.
_CHECKED = (
    CHECKER,
    "scripts/check_invariants.sh",
    "src/aiteam/__init__.py",
    "dashboard/src/App.tsx",
    "plugin/.claude-plugin/plugin.json",
    "plugin/README.md",
    "README.md",
    "README.zh-CN.md",
    "INSTALL.md",
    "INSTALL.zh-CN.md",
    *GUIDES,
)


def _pinned_path(bindir: Path) -> str:
    """PATH with python3 as this interpreter: the checker invokes python3, which on
    macOS can resolve to /usr/bin/python3 even when pytest uses the supported one."""
    bindir.mkdir()
    python_launcher(bindir / "python3")
    return str(bindir) + os.pathsep + os.environ["PATH"]


def _copy_checked_files(base: Path) -> Path:
    root = base / "repo"
    for rel in _CHECKED:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, root / rel)
    # The script imports the package from ./src and greps the tool modules.
    shutil.rmtree(root / "src")
    (root / "src").symlink_to(REPO_ROOT / "src", target_is_directory=True)
    # Invariant I6 holds the real READMEs to the version. These tests are about the counts.
    for path in (root / "README.md", root / "README.zh-CN.md"):
        text, changed = re.subn(r"(?m)^(> ⚡ \*\*)v\S+", rf"\g<1>v{__version__}", path.read_text(encoding="utf-8"))
        assert changed == 1, path
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def scratch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PATH", _pinned_path(tmp_path / "bin"))
    return _copy_checked_files(tmp_path)


def _run(root: Path) -> subprocess.CompletedProcess:
    """The whole checker, end to end."""
    return subprocess.run(
        ["bash", str(root / CHECKER)],
        capture_output=True, text=True, cwd=root, timeout=120,
    )


def _checker_halves(root: Path) -> tuple[str, str, str]:
    """The checker cut where it hands its measurements to the comparison: the measuring part,
    the arguments of that hand-over, and the comparison program."""
    text = (root / CHECKER).read_text(encoding="utf-8")
    call = text.index('\npython3 - "$VERSION"') + 1
    heredoc = text.index(" <<'PYEOF'\n", call)
    program = heredoc + len(" <<'PYEOF'\n")
    return text[:call], text[call + len("python3 - "):heredoc], text[program:text.index("\nPYEOF\n", program) + 1]


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> list[str]:
    """The checker's measurements of this tree, by its own measuring part: the arguments it
    passes the comparison. Documents are not among their sources."""
    base = tmp_path_factory.mktemp("measure")
    root = _copy_checked_files(base)
    measure, arguments, _ = _checker_halves(root)
    harness = root / "scripts" / "measure.sh"
    harness.write_text(measure + f"printf '%s\\0' {arguments}\n", encoding="utf-8")
    proc = subprocess.run(["bash", str(harness)], capture_output=True, text=True, cwd=root, timeout=120,
                          env={**os.environ, "PATH": _pinned_path(base / "bin")})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout.split("\0")[:-1]


def _compare(root: Path, measured: list[str]) -> subprocess.CompletedProcess:
    """The checker's comparison of the documents under ``root`` with ``measured``, run as the
    script runs it (its python3 is this interpreter, see _pinned_path)."""
    return subprocess.run(
        [sys.executable, "-", *measured], input=_checker_halves(root)[2],
        capture_output=True, text=True, cwd=root, timeout=120,
    )


def _plant(root: Path, name: str, line: str) -> None:
    path = root / name
    path.write_text(path.read_text(encoding="utf-8") + f"\n{line}\n", encoding="utf-8")


def test_real_readmes_match_the_rule_tables(scratch_repo):
    proc = _run(scratch_repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"规则 {RULES}" in proc.stdout


def test_the_whole_checker_fails_on_a_drifted_rule_count(scratch_repo):
    _plant(scratch_repo, "README.md", f"| Rules | 4-layer defense ({RULES - 1} rules) |")
    proc = _run(scratch_repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "规则数声明" in proc.stdout


@pytest.mark.parametrize(
    ("name", "line"),
    [
        pytest.param("README.md", f"- Rule system: {RULES + 10}+ rules", id="en-inflated-plus"),
        pytest.param("README.md", f"| Rules | 4-layer defense ({RULES - 1} rules) |", id="en-stale"),
        pytest.param("README.md", f"- Rule system: {RULES}+ rules", id="en-plus-on-exact"),
        pytest.param("README.zh-CN.md", f"- 规则体系：{RULES + 10}+ 条规则", id="zh-inflated-plus"),
        pytest.param("README.zh-CN.md", f"| 规则 | 四层防线（{RULES - 1} 条规则）|", id="zh-stale"),
        pytest.param("docs/features.md", f"- Rule system: {RULES - 1} rules", id="guide-stale"),
    ],
)
def test_drifted_rule_count_fails(scratch_repo, measured, name, line):
    _plant(scratch_repo, name, line)
    proc = _compare(scratch_repo, measured)
    assert proc.returncode == 1, proc.stdout
    assert "规则数声明" in proc.stdout


@pytest.mark.parametrize(
    ("name", "line"),
    [
        pytest.param("README.md", "- Bootstrap compression (23 to 5 core rules)", id="en-top5"),
        pytest.param("README.zh-CN.md", "- 启动简报压缩（23 → 5 条核心规则）", id="zh-top5"),
    ],
)
def test_top5_mentions_are_not_rule_count_claims(scratch_repo, measured, name, line):
    _plant(scratch_repo, name, line)
    proc = _compare(scratch_repo, measured)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(
    ("name", "original", "replacement"),
    [
        pytest.param("docs/mcp-tools.md", " = 30 tools", " = 29 tools", id="en-default-count"),
        pytest.param("docs/mcp-tools.zh-CN.md", " = 30 工具", " = 29 工具", id="zh-default-count"),
        pytest.param("docs/mcp-tools.md", "| task * | 9 |", "| task * | 8 |", id="en-task-count"),
        pytest.param("docs/mcp-tools.zh-CN.md", "| analytics | 4 |", "| analytics | 3 |", id="zh-analytics-count"),
        pytest.param(
            "docs/mcp-tools.md", "task,team,memory,infra,reports,notices", "task,team,memory,infra,reports",
            id="default-member-missing",
        ),
        pytest.param("docs/mcp-tools.zh-CN.md", "| notices * |", "| notices |", id="default-marker-missing"),
        pytest.param(
            "docs/technical-reference.md", "ecosystem.py, external_exec.py,", "ecosystem.py,", id="module-file-missing",
        ),
        pytest.param(
            "docs/mcp-tools.md", "19 capability-domain toolsets", "20 capability-domain toolsets", id="group-total",
        ),
        pytest.param(
            "docs/technical-reference.zh-CN.md", "20 个工具模块", "19 个工具模块", id="module-total",
        ),
    ],
)
def test_toolset_detail_drift_fails(scratch_repo, measured, name, original, replacement):
    """Replay real stale claims without changing the registry or weakening its checks."""
    path = scratch_repo / name
    text = path.read_text(encoding="utf-8")
    assert original in text
    path.write_text(text.replace(original, replacement, 1), encoding="utf-8")
    proc = _compare(scratch_repo, measured)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "toolset" in proc.stdout


@pytest.mark.parametrize("doc, claim, label", [
    ("plugin/README.md", "8 agent templates", "plugin/README.md"),
    ("docs/technical-reference.zh-CN.md", "8 个 Agent 模板中有 7 个声明最小权限", "docs/technical-reference.zh-CN.md"),
], ids=["template-count-missing-in-plugin-readme", "least-privilege-missing-in-zh"])
def test_each_document_carries_its_own_template_claims(scratch_repo, measured, doc, claim, label):
    """One document's claim must not cover for another document that lost its own."""
    path = scratch_repo / doc
    text = path.read_text(encoding="utf-8")
    assert claim in text
    path.write_text(text.replace(claim, "agent templates"), encoding="utf-8")
    proc = _compare(scratch_repo, measured)
    assert proc.returncode == 1, proc.stdout
    assert label in proc.stdout, proc.stdout
