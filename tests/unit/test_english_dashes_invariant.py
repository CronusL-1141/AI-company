"""Exercise I29 and I29b's executable checker against regressions in scratch sources."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/check_english_dashes.py"
GUIDES = tuple(f"docs/{name}.md" for name in
               ("installation", "features", "dashboard", "usage", "mcp-tools", "technical-reference"))
SOURCES = ("dashboard/src/i18n/en.ts", "README.md", "CHANGELOG.md", *GUIDES)


@pytest.fixture()
def scratch(tmp_path: Path) -> Path:
    for relative in (SCRIPT, *SOURCES):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    return tmp_path


def run(root: Path, scope: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(root / SCRIPT), scope],
        capture_output=True, text=True, timeout=10,
    )


def _insert_before(path: Path, marker: str, line: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert marker in text
    path.write_text(text.replace(marker, line + marker, 1), encoding="utf-8")


@pytest.mark.parametrize("scope", ["dashboard", "docs"])
def test_current_text_passes(scratch: Path, scope: str):
    result = run(scratch, scope)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "无例外" in result.stdout


def test_scope_is_required(scratch: Path):
    assert run(scratch, "everything").returncode == 2


@pytest.mark.parametrize("dash", ["\u2014", r"\u2014", r"\u{2014}"], ids=["raw", "escape", "braced"])
def test_reintroduced_punctuation_fails(scratch: Path, dash: str):
    source = scratch / "dashboard/src/i18n/en.ts"
    with source.open("a", encoding="utf-8") as stream:
        stream.write(f"\nconst regression = 'Do this {dash} then that';\n")
    result = run(scratch, "dashboard")
    assert result.returncode == 1
    assert "en.ts:" in result.stdout
    assert "regression" in result.stdout


def test_missing_data_marker_has_no_exception(scratch: Path):
    # A lone dash for missing data once had an exemption of its own.
    source = scratch / "dashboard/src/i18n/en.ts"
    with source.open("a", encoding="utf-8") as stream:
        stream.write("\nconst missingData = '\u2014';\n")
    result = run(scratch, "dashboard")
    assert result.returncode == 1
    assert "missingData" in result.stdout


@pytest.mark.parametrize("missing", [False, True], ids=["empty", "missing"])
def test_unavailable_source_fails(scratch: Path, missing: bool):
    source = scratch / "dashboard/src/i18n/en.ts"
    if missing:
        source.unlink()
    else:
        source.write_text("")
    assert run(scratch, "dashboard").returncode == 1


@pytest.mark.parametrize("name", ["README.md", *GUIDES])
def test_em_dash_anywhere_in_the_readme_or_a_guide_fails(scratch: Path, name: str):
    with (scratch / name).open("a", encoding="utf-8") as stream:
        stream.write("\nThe tail of the document \u2014 regression.\n")
    result = run(scratch, "docs")
    assert result.returncode == 1
    assert f"{name}:" in result.stdout and "regression" in result.stdout


def test_em_dash_in_a_current_changelog_section_fails(scratch: Path):
    _insert_before(scratch / "CHANGELOG.md", "## [1.18.2]", "- A current entry \u2014 regression.\n\n")
    result = run(scratch, "docs")
    assert result.returncode == 1
    assert "CHANGELOG.md:" in result.stdout and "regression" in result.stdout


def test_published_changelog_sections_keep_their_text(scratch: Path):
    # 1.18.2 and older match their GitHub Release bodies byte for byte; they are not rewritten.
    _insert_before(scratch / "CHANGELOG.md", "## [1.18.1]", "- A published entry \u2014 as released.\n\n")
    result = run(scratch, "docs")
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("change", ["no-frozen-section", "nothing-above-it", "missing-readme", "missing-guide"])
def test_unscoped_docs_fail(scratch: Path, change: str):
    changelog = scratch / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    if change == "no-frozen-section":
        changelog.write_text(text[:text.index("## [1.18.2]")], encoding="utf-8")
    elif change == "nothing-above-it":
        changelog.write_text("# Changelog\n\n" + text[text.index("## [1.18.2]"):], encoding="utf-8")
    else:
        (scratch / ("README.md" if change == "missing-readme" else GUIDES[0])).unlink()
    assert run(scratch, "docs").returncode == 1
