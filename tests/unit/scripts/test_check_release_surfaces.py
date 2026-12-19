"""I46: MCP launch, embedded versions and frontmatter names (scripts/check_release_surfaces.py)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check_release_surfaces.py"
COPIED = ("plugin/.mcp.json", ".mcp.json.example", "install.py", "src/aiteam/__init__.py")
NAMED = ("plugin/skills", ".claude/skills", "plugin/agents", "plugin/commands", ".claude/agents")


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    for relative in COPIED:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, tmp_path / relative)
    for relative in NAMED:
        shutil.copytree(ROOT / relative, tmp_path / relative)
    return tmp_path


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root)], capture_output=True, text=True,
                          encoding="utf-8", check=False)


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_the_copied_tree_passes(root: Path) -> None:
    result = _run(root)
    assert result.returncode == 0, result.stdout


def test_a_module_argument_changed_in_one_place_fails(root: Path) -> None:
    path = root / "plugin/.mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["ai-team-os"]["args"].append("--stdio")
    path.write_text(json.dumps(data), encoding="utf-8")
    result = _run(root)
    assert result.returncode == 1 and "MCP 启动方式不一致" in result.stdout, result.stdout


def test_an_environment_variable_in_one_place_fails(root: Path) -> None:
    _edit(root / "install.py", '"args": ["-m", "aiteam.mcp.server"],\n    }',
          '"args": ["-m", "aiteam.mcp.server"],\n        "env": {"AITEAM_X": "1"},\n    }')
    result = _run(root)
    assert result.returncode == 1 and "MCP 启动方式不一致" in result.stdout, result.stdout


def test_a_lost_installer_entry_fails(root: Path) -> None:
    _edit(root / "install.py", 'entry = {"command": sys.executable, "args": ["-m", "aiteam.mcp.server"],',
          'entry = {"command": sys.executable, "args": ["-m", "aiteam.mcp.other"],')
    result = _run(root)
    assert result.returncode == 1 and "实有 1 处" in result.stdout, result.stdout


def _version(root: Path) -> str:
    return re.search(r'^__version__ = "([^"]+)"', (root / "src/aiteam/__init__.py").read_text(encoding="utf-8"),
                     re.M).group(1)


def test_an_embedded_package_version_fails(root: Path) -> None:
    version = _version(root)
    with (root / "install.py").open("a", encoding="utf-8") as handle:
        handle.write(f'\nPINNED = "{version}"\n')
    result = _run(root)
    assert result.returncode == 1 and f"内嵌了版本号 {version}" in result.stdout, result.stdout


def test_a_comment_or_docstring_naming_the_version_is_history_not_an_embedded_version(root: Path) -> None:
    """Found by the first rehearsal: install.py notes what a release retired, in comments."""
    version = _version(root)
    with (root / "install.py").open("a", encoding="utf-8") as handle:
        handle.write(f'\n# retired in v{version}\ndef retired():\n    """Gone since v{version}."""\n')
    result = _run(root)
    assert result.returncode == 0, result.stdout


def test_a_longer_number_containing_the_version_is_not_an_embedded_version(root: Path) -> None:
    version = _version(root)
    with (root / "install.py").open("a", encoding="utf-8") as handle:
        handle.write(f"\n# not a version: 1{version}.4\n")
    assert _run(root).returncode == 0


@pytest.mark.parametrize("relative", ["plugin/skills/os-channel/SKILL.md", "plugin/agents/builder.md",
                                      "plugin/commands/os-up.md", ".claude/skills/os-release/SKILL.md"])
def test_a_frontmatter_name_that_differs_from_its_file_fails(root: Path, relative: str) -> None:
    path = root / relative
    name = path.parent.name if path.name == "SKILL.md" else path.stem
    _edit(path, f"name: {name}\n", f"name: {name}-renamed\n")
    result = _run(root)
    assert result.returncode == 1 and f"{name}-renamed" in result.stdout, result.stdout
