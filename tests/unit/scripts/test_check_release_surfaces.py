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


def _launch_env(root: Path, ports: tuple[int, int, int]) -> None:
    """The API address in all four launch definitions, on the given ports (plugin, example, both installer entries)."""
    for relative, port in zip(("plugin/.mcp.json", ".mcp.json.example"), ports, strict=False):
        path = root / relative
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"]["ai-team-os"]["env"] = {"AITEAM_API_URL": f"http://127.0.0.1:{port}"}
        path.write_text(json.dumps(data), encoding="utf-8")
    path = root / "install.py"
    text = path.read_text(encoding="utf-8")
    assert text.count('"args": ["-m", "aiteam.mcp.server"],') == 2
    path.write_text(text.replace('"args": ["-m", "aiteam.mcp.server"],', '"args": ["-m", "aiteam.mcp.server"], '
                                 f'"env": {{"AITEAM_API_URL": "http://127.0.0.1:{ports[2]}"}},'), encoding="utf-8")


def test_the_same_environment_everywhere_passes(root: Path) -> None:
    _launch_env(root, (9100, 9100, 9100))
    result = _run(root)
    assert result.returncode == 0, result.stdout


def test_one_variable_on_three_ports_fails(root: Path) -> None:
    """Found by the release review: the same keys with different values passed."""
    _launch_env(root, (9100, 9101, 9102))
    result = _run(root)
    assert result.returncode == 1 and "MCP 启动方式不一致" in result.stdout and ":9101" in result.stdout, result.stdout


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


def test_an_old_version_in_a_launch_path_fails(root: Path) -> None:
    """Found by the release review: only this release's version was looked for, so a path through an old
    release's folder passed."""
    major, minor, _ = map(int, _version(root).split("."))
    old = f"{major}.{minor - 1 if minor else minor + 1}.7"  # a release other than this one
    path = root / "plugin/.mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["ai-team-os"]["command"] = f"/opt/ai-team-os/{old}/bin/python3"
    path.write_text(json.dumps(data), encoding="utf-8")
    result = _run(root)
    assert result.returncode == 1 and f"内嵌了版本号 {old}" in result.stdout, result.stdout


def test_a_comment_or_docstring_naming_the_version_is_history_not_an_embedded_version(root: Path) -> None:
    """Found by the first rehearsal: install.py notes what a release retired, in comments."""
    version = _version(root)
    with (root / "install.py").open("a", encoding="utf-8") as handle:
        handle.write(f'\n# retired in v{version}\ndef retired():\n    """Gone since v{version}."""\n')
    result = _run(root)
    assert result.returncode == 0, result.stdout


def test_a_longer_dotted_number_is_not_an_embedded_version(root: Path) -> None:
    with (root / "install.py").open("a", encoding="utf-8") as handle:
        handle.write('\nLOOPBACK = "127.0.0.1"\n')
    assert _run(root).returncode == 0


@pytest.mark.parametrize("relative", ["plugin/skills/os-channel/SKILL.md", "plugin/agents/builder.md",
                                      "plugin/commands/os-up.md", ".claude/skills/os-release/SKILL.md"])
def test_a_frontmatter_name_that_differs_from_its_file_fails(root: Path, relative: str) -> None:
    path = root / relative
    name = path.parent.name if path.name == "SKILL.md" else path.stem
    _edit(path, f"name: {name}\n", f"name: {name}-renamed\n")
    result = _run(root)
    assert result.returncode == 1 and f"{name}-renamed" in result.stdout, result.stdout
