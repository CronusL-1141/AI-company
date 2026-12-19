"""I45: the Chinese CHANGELOG mirrors the English one (scripts/check_changelog_mirror.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check_changelog_mirror.py"

ENGLISH = """# Changelog

## [Unreleased]

### Added
- one
- two

## [1.2.0] - 2026-12-01

- lead entry

### Fixed
- a fix
"""
CHINESE = """# 更新日志

## [未发布]

### 新增
- 一
- 二

## [1.2.0] - 2026-12-01

- 引言条目

### 修复
- 一处修复
"""


def _run(root: Path, english: str, chinese: str) -> subprocess.CompletedProcess:
    (root / "CHANGELOG.md").write_text(english, encoding="utf-8")
    (root / "CHANGELOG.zh-CN.md").write_text(chinese, encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root)], capture_output=True, text=True,
                          encoding="utf-8", check=False)


def test_mirrored_changelogs_pass(tmp_path: Path) -> None:
    result = _run(tmp_path, ENGLISH, CHINESE)
    assert result.returncode == 0, result.stdout
    assert "2 个版本段" in result.stdout


@pytest.mark.parametrize(("chinese", "says"), [
    pytest.param(CHINESE.replace("## [未发布]\n\n### 新增\n- 一\n- 二\n\n", ""), "中文缺 ['未发布']",
                 id="release-section-missing"),
    pytest.param(CHINESE.replace("2026-12-01", "2026-12-02"), "日期不同", id="date"),
    pytest.param(CHINESE.replace("- 二\n", ""), "条目数不同", id="entry-missing"),
    pytest.param(CHINESE.replace("### 修复\n- 一处修复\n", "- 一处修复\n"), "条目数不同", id="subsection-missing"),
    pytest.param(CHINESE.replace("- 引言条目\n", ""), "条目数不同", id="lead-entry-missing"),
])
def test_a_translation_that_falls_behind_fails(tmp_path: Path, chinese: str, says: str) -> None:
    result = _run(tmp_path, ENGLISH, chinese)
    assert result.returncode == 1, result.stdout
    assert says in result.stdout, result.stdout


def test_sections_out_of_order_fail(tmp_path: Path) -> None:
    head, rest = CHINESE.split("## [1.2.0]")
    swapped = "# 更新日志\n\n## [1.2.0]" + rest + "\n" + head.replace("# 更新日志\n\n", "")
    result = _run(tmp_path, ENGLISH, swapped)
    assert result.returncode == 1 and "顺序不同" in result.stdout, result.stdout


def test_the_repository_changelogs_mirror_each_other() -> None:
    result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, encoding="utf-8",
                            check=False)
    assert result.returncode == 0, result.stdout
