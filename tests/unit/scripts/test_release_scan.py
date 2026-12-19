"""The public surface of a release, scanned for private words (scripts/release_scan.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import GIT, git, script_module

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_scan.py"
WORD = "zebrafinch"


def _commit(repo: Path, files: dict[str, str], message: str, env: dict | None = None) -> None:
    for relative, text in files.items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", message], check=True, capture_output=True,
                   env={**os.environ, **(env or {})})


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    _commit(repo, {".gitignore": "docs/*\n", "a.txt": f"an old line about {WORD}\n"}, "base")
    git(repo, "tag", "base")
    (repo / "docs").mkdir()
    (repo / "docs" / "secret-plan-notes.md").write_text("private\n", encoding="utf-8")
    (repo / "docs" / "workflows.md").write_text("private but a plain word\n", encoding="utf-8")
    return repo


def _scan(repo: Path, tmp_path: Path, *extra: str, words: str | None = f"re:\\b{WORD}\\b\n") -> tuple[int, dict]:
    word_file = tmp_path / "words.txt"
    if words is not None:
        word_file.write_text(words, encoding="utf-8")
    out = tmp_path / "scan.json"
    result = subprocess.run([sys.executable, str(SCRIPT), "--words", str(word_file), "--base", "base",
                             "--repo", str(repo), "--json", str(out), *extra], capture_output=True, text=True,
                            encoding="utf-8", check=False)
    return result.returncode, (json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"out": result.stdout})


def _kinds(found: dict) -> dict[str, list[str]]:
    kinds: dict[str, list[str]] = {}
    for hit in found["hits"]:
        kinds.setdefault(hit["kind"], []).append(hit["where"])
    return kinds


def test_each_public_surface_is_reported(repo: Path, tmp_path: Path) -> None:
    _commit(repo, {"b.txt": "clean\n"}, f"release notes mention {WORD}")
    git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, {"c.txt": "side work\n"}, "side")
    git(repo, "checkout", "-q", "master")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    (repo / "c.txt").write_text(f"side work\nonly in the merge {WORD}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side")
    _commit(repo, {"d.txt": "clean\n"}, "by someone", {"GIT_AUTHOR_EMAIL": f"{WORD}@example.invalid"})
    _commit(repo, {f"notes/{WORD}.txt": "clean\n"}, "a new path")
    subprocess.run([*GIT, "-C", str(repo), "tag", "-a", "v9.9.9", "-m", f"v9.9.9 - {WORD}"], check=True)
    (repo / "draft.txt").write_text(f"untracked {WORD}\n", encoding="utf-8")
    message = tmp_path / "commit-message.txt"
    message.write_text(f"release {WORD}\n", encoding="utf-8")
    code, found = _scan(repo, tmp_path, "--worktree", str(repo), "--tag", "v9.9.9", "--message", str(message))
    assert code == 1
    kinds = _kinds(found)
    assert len(kinds["1"]) == 2  # the commit's message and the draft
    merge = git(repo, "log", "-1", "--format=%h", "--merges").strip()
    assert f"c.txt (commit {merge})" in kinds["2"], kinds  # the hit names the merge that carries it
    added = git(repo, "log", "-1", "--format=%h", "--", f"notes/{WORD}.txt").strip()
    assert kinds["3"] == [f"A (commit {added})"] and kinds["5"] and kinds["6"], kinds
    assert "draft.txt:1" in kinds["4"] and "path draft.txt" not in kinds["4"]
    assert f"t <{WORD}@example.invalid>" in found["new_identities"]


def test_a_line_already_published_is_not_reported_again(repo: Path, tmp_path: Path) -> None:
    _commit(repo, {"moved.txt": f"  an old line about {WORD}\n", "new.txt": f"a new line about {WORD}\n"}, "move")
    code, found = _scan(repo, tmp_path)
    assert code == 1
    assert [hit["where"].split(" (")[0] for hit in found["hits"]] == ["new.txt"]


def test_private_document_names_come_from_the_ignored_docs(repo: Path, tmp_path: Path) -> None:
    _commit(repo, {"e.txt": "see secret-plan-notes for workflows\n"}, "cite")
    code, found = _scan(repo, tmp_path, "--private-docs-from", str(repo), words="# nothing listed\n")
    assert code == 1
    assert [hit["term"] for hit in found["hits"]] == ["doc:secret-plan-notes"]


def test_a_private_folder_counts_by_its_path_and_a_large_one_not_by_file_names(
        repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drafts = repo / "docs" / "manuscript-drafts"
    drafts.mkdir()
    for number in range(3):
        (drafts / f"chapter-{number}-outline.md").write_text("private\n", encoding="utf-8")
    _commit(repo, {"e.txt": "see docs/manuscript-drafts and chapter-1-outline\n"}, "cite")
    small = _scan(repo, tmp_path, "--private-docs-from", str(repo), words="# nothing listed\n")[1]
    assert sorted(hit["term"] for hit in small["hits"]) == ["doc:chapter-1-outline", "doc:docs/manuscript-drafts"]
    scan = script_module("release_scan")
    monkeypatch.setattr(scan, "FOLDER_FILES_MAX", 2)
    names = scan.private_doc_names(repo)
    assert "docs/manuscript-drafts" in names and "chapter-1-outline" not in names, names


def test_a_clean_range_passes(repo: Path, tmp_path: Path) -> None:
    _commit(repo, {"f.txt": "nothing to see\n"}, "clean")
    assert _scan(repo, tmp_path)[0] == 0


def test_no_word_list_is_not_zero_hits(repo: Path, tmp_path: Path) -> None:
    code, found = _scan(repo, tmp_path, words=None)
    assert code == 2 and "没有词表" in found["out"]
