"""The gate's verdict carries over to the frozen commit only when every difference is listed
(scripts/release_evidence.py, release step "证据复用")."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import git

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_evidence.py"
_spec = importlib.util.spec_from_file_location("release_evidence_under_test", SCRIPT)
evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evidence)

FILES = {
    "pyproject.toml": 'version = "1.2.3"\n',
    "README.md": "> v1.2.3 is out\n\nSome wording.\n",
    "CHANGELOG.md": "## [1.2.3] - 2026-12-01\n\n- a line\n",
    "install.py": "print('install')\n",
    "plugin/config/asset-ledger.json": "{}\n",
}


def _commit(repo: Path, changes: dict[str, str]) -> str:
    for relative, text in changes.items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "change")
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture()
def repo(tmp_path: Path) -> tuple[Path, str]:
    git(tmp_path, "init", "-q")
    return tmp_path, _commit(tmp_path, FILES)


def _run(repo: Path, candidate: str, frozen: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), candidate, frozen], cwd=repo, capture_output=True,
                          text=True, encoding="utf-8")


def test_a_wording_change_in_a_listed_file_carries_the_verdict_over(repo):
    path, candidate = repo
    frozen = _commit(path, {"README.md": FILES["README.md"].replace("Some", "Better"),
                            "CHANGELOG.md": FILES["CHANGELOG.md"] + "- another line\n"})
    result = _run(path, candidate, frozen)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"candidate {candidate}" in result.stdout and f"frozen    {frozen}" in result.stdout
    assert "  listed   M README.md (readers: pyproject.toml," in result.stdout
    assert "verdict: carries over" in result.stdout


@pytest.mark.parametrize(("changes", "line"), [
    ({"install.py": "print('installer')\n"}, "  outside  M install.py (not on the list)"),
    ({"README.md": FILES["README.md"].replace("is out", "has shipped")}, "M README.md (a version number changed)"),
    ({"pyproject.toml": 'version = "1.2.4"\n'}, "M pyproject.toml (not on the list)"),
    ({"plugin/config/asset-ledger.json": '{"active": {}}\n'}, "M plugin/config/asset-ledger.json (asset ledger)"),
    ({"tests/unit/test_new.py": "def test_x():\n    pass\n"}, "A tests/unit/test_new.py (not on the list)"),
], ids=["unlisted", "version-line", "version-file", "ledger", "test-file"])
def test_any_other_difference_keeps_the_verdict_from_carrying_over(repo, changes, line):
    path, candidate = repo
    frozen = _commit(path, {"README.md": FILES["README.md"].replace("Some", "Better"), **changes})
    result = _run(path, candidate, frozen)
    assert result.returncode == 1, result.stdout + result.stderr
    assert line in result.stdout
    assert "  listed   M README.md" in result.stdout or "README.md (a version" in result.stdout
    assert "verdict: does NOT carry over" in result.stdout


def test_a_version_line_counts_with_either_commits_version(repo):
    path, candidate = repo
    _commit(path, {"pyproject.toml": 'version = "1.2.4"\n'})
    frozen = _commit(path, {"CHANGELOG.md": "## [1.2.4] - 2026-12-02\n\n" + FILES["CHANGELOG.md"]})
    assert "M CHANGELOG.md (a version number changed)" in _run(path, candidate, frozen).stdout


def test_no_difference_carries_over(repo):
    path, candidate = repo
    result = _run(path, candidate, candidate)
    assert (result.returncode, "0 paths differ:" in result.stdout) == (0, True)


def test_an_unknown_commit_is_an_error(repo):
    path, candidate = repo
    result = _run(path, candidate, "no-such-ref")
    assert result.returncode == 2 and result.stderr


# ── the list itself ────────────────────────────────────────────────────


def test_the_list_never_holds_a_version_file_a_test_or_an_asset_the_ledger_covers():
    listed = set(evidence.WHITELIST)
    assert listed.isdisjoint(evidence.VERSION_FILES)
    assert {path for path in listed if path.startswith("tests/")} == {"tests/unit/test_os_release_skill.py"}
    assert [path for path in listed
            if path.startswith(("plugin/skills/", "plugin/commands/")) or path in ("plugin/loop.md",
                                                                                 evidence.ASSET_LEDGER)] == []


def test_every_listed_file_and_reader_exists_and_each_reader_names_the_file():
    for path, entry in evidence.WHITELIST.items():
        assert (ROOT / path).is_file(), path
        assert entry.why, path
        for reader in entry.readers:
            assert Path(path).name in (ROOT / reader).read_text(encoding="utf-8"), (path, reader)
