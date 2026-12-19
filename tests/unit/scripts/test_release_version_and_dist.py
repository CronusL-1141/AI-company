"""Release preparation scripts: the version in five files (release_version.py) and the two
Dashboard builds (release_dist.py)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
VERSION_FILES = ("pyproject.toml", "src/aiteam/__init__.py", "plugin/.claude-plugin/plugin.json",
                 "plugin/.claude-plugin/marketplace.json", ".claude-plugin/marketplace.json")


def _run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, encoding="utf-8", check=False)


@pytest.fixture()
def versioned(tmp_path: Path) -> Path:
    for relative in VERSION_FILES:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, tmp_path / relative)
    return tmp_path


def _version_script() -> str:
    return str(ROOT / "scripts" / "release_version.py")


def test_the_five_files_change_only_where_i2_reads(versioned: Path) -> None:
    before = {relative: (versioned / relative).read_text(encoding="utf-8") for relative in VERSION_FILES}
    old = _run(_version_script(), "0.0.1", "--root", str(versioned))
    assert old.returncode == 0, old.stdout
    for relative in VERSION_FILES:
        after = (versioned / relative).read_text(encoding="utf-8")
        changed = [(a, b) for a, b in zip(before[relative].splitlines(), after.splitlines(), strict=True) if a != b]
        assert len(changed) == 1 and "0.0.1" in changed[0][1], (relative, changed)
    assert '"version": "1.0.0"' in (versioned / ".claude-plugin/marketplace.json").read_text(encoding="utf-8")
    again = _run(_version_script(), "0.0.1", "--root", str(versioned))
    assert again.returncode == 0 and "没有改动" in again.stdout


def test_versions_that_already_disagree_write_nothing(versioned: Path) -> None:
    path = versioned / "plugin/.claude-plugin/plugin.json"
    path.write_text(path.read_text(encoding="utf-8").replace('"version": "', '"version": "9', 1), encoding="utf-8")
    before = {relative: (versioned / relative).read_bytes() for relative in VERSION_FILES}
    result = _run(_version_script(), "0.0.1", "--root", str(versioned))
    assert result.returncode == 1 and "I2 红" in result.stdout, result.stdout
    assert {relative: (versioned / relative).read_bytes() for relative in VERSION_FILES} == before


def test_a_version_spelled_twice_where_i2_reads_writes_nothing(versioned: Path) -> None:
    path = versioned / "pyproject.toml"
    old = path.read_text(encoding="utf-8")
    version = old.split('version = "', 1)[1].split('"', 1)[0]
    path.write_text(old + f'\n[tool.extra]\nversion = "{version}"\n', encoding="utf-8")
    result = _run(_version_script(), "0.0.1", "--root", str(versioned))
    assert result.returncode == 1 and "出现 2 次" in result.stdout, result.stdout
    assert version in (versioned / "src/aiteam/__init__.py").read_text(encoding="utf-8")


FAKE_NPM = """#!{python}
import pathlib, sys
dashboard = pathlib.Path(sys.argv[sys.argv.index("--prefix") + 1])
if (dashboard / "FAIL").exists():
    sys.exit(3)
dist = dashboard / "dist"
(dist / "assets").mkdir(parents=True, exist_ok=True)
(dist / "assets" / "index-new.js").write_text("console.log('new')\\n")
(dist / "index.html").write_text('<script type="module" src="/assets/index-new.js"></script>\\n')
"""


@pytest.fixture()
def dashboard(tmp_path: Path) -> tuple[Path, str]:
    (tmp_path / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "check_dashboard_dist.py", tmp_path / "scripts")
    (tmp_path / "dashboard").mkdir()
    stale = tmp_path / "plugin" / "dashboard-dist" / "assets"
    stale.mkdir(parents=True)
    (stale / "index-old.js").write_text("console.log('old')\n")
    (stale.parent / "index.html").write_text('<script type="module" src="/assets/index-old.js"></script>\n')
    npm = tmp_path / "npm"
    npm.write_text(FAKE_NPM.format(python=sys.executable), encoding="utf-8")
    npm.chmod(npm.stat().st_mode | stat.S_IXUSR)
    return tmp_path, str(npm)


@pytest.mark.skipif(os.name == "nt", reason="the fake npm is a script with a shebang")
def test_the_copy_is_replaced_by_a_fresh_build(dashboard: tuple[Path, str]) -> None:
    root, npm = dashboard
    result = _run(str(ROOT / "scripts" / "release_dist.py"), "--root", str(root), "--npm", npm)
    assert result.returncode == 0, result.stdout + result.stderr
    copy = root / "plugin" / "dashboard-dist"
    assert sorted(p.name for p in (copy / "assets").iterdir()) == ["index-new.js"]
    assert not (copy / "dist").exists()


@pytest.mark.skipif(os.name == "nt", reason="the fake npm is a script with a shebang")
def test_a_failed_build_leaves_the_copy_alone(dashboard: tuple[Path, str]) -> None:
    root, npm = dashboard
    (root / "dashboard" / "FAIL").touch()
    result = _run(str(ROOT / "scripts" / "release_dist.py"), "--root", str(root), "--npm", npm)
    assert result.returncode == 1 and "构建失败" in result.stdout, result.stdout
    assert (root / "plugin" / "dashboard-dist" / "assets" / "index-old.js").is_file()
