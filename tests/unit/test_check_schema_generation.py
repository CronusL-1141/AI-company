"""I42 machine check: the migration code and the schema generation move together
(scripts/check_schema_generation.py)."""

from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path

import pytest
from testlib import script_module

ROOT = Path(__file__).resolve().parents[2]
checker = script_module("check_schema_generation")


@pytest.fixture
def tree(tmp_path):
    """A copy of the files the digest covers."""
    for relative in checker.COVERED:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / relative, tmp_path / relative)
    return tmp_path


def _edit(tree: Path, relative: str, old: str | None, new: str) -> None:
    """Replace the one *old* with *new*; append *new* when *old* is None."""
    path = tree / relative
    text = path.read_text(encoding="utf-8")
    if old is None:
        path.write_text(text + new, encoding="utf-8")
        return
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _text(source: str) -> str:
    return checker.code_text(source, checker._definitions(ast.parse(source)))


def test_comments_docstrings_and_spacing_do_not_count():
    source = 'X = 1\n\n\ndef f(a):\n    """Doc."""\n    return a  +  X  # why\n'
    reworded = '# A note.\nX = 1\n\ndef f(a):\n    """Other words,\n    two lines."""\n    return a + X\n'
    assert _text(source) != _text(source.replace("X  #", "2 * X  #"))
    assert _text(source).split() == _text(reworded).split()


@pytest.mark.parametrize(("relative", "old", "new"), [
    ("src/aiteam/storage/connection.py", 'COLUMNS_TO_ENSURE: list[tuple[str, str, str]] = [\n',
     'COLUMNS_TO_ENSURE: list[tuple[str, str, str]] = [\n    ("tasks", "probe", "TEXT"),\n'),
    ("src/aiteam/storage/models.py", None, "\nIndex('ix_probe', 'probe')\n"),
    ("src/aiteam/sync/tables.py", '"governance_lease": ', '"probe_table": "probe",\n    "governance_lease": '),
    ("src/aiteam/api/deps.py", "async def _run_startup_backfills(repo: StorageRepository) -> None:\n",
     "async def _run_startup_backfills(repo: StorageRepository) -> None:\n    await probe(repo)\n"),
    ("src/aiteam/api/deps.py", "orphan_teams = [t for t in teams if not t.project_id]",
     "orphan_teams = [t for t in teams]"),
    ("src/aiteam/storage/repository.py",
     '                sa_update(EcosystemDeepReviewModel)\n'
     '                .where(EcosystemDeepReviewModel.stage_status == "shallow_done")\n',
     '                sa_update(EcosystemDeepReviewModel)\n'),
    ("src/aiteam/storage/repository.py", "    return utc_now()\n\n\ndef _task_memo_to_legacy",
     "    return datetime.min\n\n\ndef _task_memo_to_legacy"),
], ids=["column", "module-level-index", "table-set", "startup-backfill", "startup-team-linking",
        "repository-backfill-filter", "repository-backfill-helper"])
def test_a_change_that_shapes_databases_moves_the_digest(tree, relative, old, new):
    before = checker.migration_digest(tree)
    _edit(tree, relative, old, new)
    assert checker.migration_digest(tree) != before


@pytest.mark.parametrize(("relative", "old", "new"), [
    ("src/aiteam/storage/connection.py", "def get_engine(db_url: str | None = None) -> AsyncEngine:\n",
     "def get_engine(db_url: str | None = None) -> AsyncEngine:  # plumbing\n    probe()\n"),
    ("src/aiteam/api/deps.py", "def get_repository() -> StorageRepository:\n",
     "def get_repository() -> StorageRepository:\n    probe()\n"),
    ("src/aiteam/storage/models.py", None, "\n# a comment only\n"),
    ("src/aiteam/storage/repository.py",
     "            stmt = select(TeamModel).order_by(TeamModel.created_at.desc())\n",
     "            stmt = select(TeamModel).order_by(TeamModel.created_at)\n"),
], ids=["session-plumbing", "request-wiring", "comment", "repository-read"])
def test_other_code_leaves_the_digest(tree, relative, old, new):
    before = checker.migration_digest(tree)
    _edit(tree, relative, old, new)
    assert checker.migration_digest(tree) == before


def test_a_renamed_startup_step_is_named(tree):
    """The startup steps are named in the check: one renamed would leave its code out."""
    _edit(tree, "src/aiteam/api/deps.py", "async def _auto_create_projects(", "async def _link_orphan_teams(")
    with pytest.raises(SystemExit, match="_auto_create_projects"):
        checker.migration_digest(tree)


def test_verdict_names_what_moved_alone():
    record = {"generation": 3, "migration_digest": "a" * 64}
    assert checker.verdict(record, "a" * 64, 3) == []
    [digest_alone] = checker.verdict(record, "b" * 64, 3)
    assert "SCHEMA_GENERATION 加一" in digest_alone and "不动代号" in digest_alone
    [generation_alone] = checker.verdict(record, "a" * 64, 4)
    assert "SCHEMA_GENERATION 是 4" in generation_alone


@pytest.mark.parametrize(("readable", "holds"), [(2, False), (3, True), (4, True), (5, False)])
def test_the_readable_generation_is_this_codes_or_the_next(tmp_path, readable, holds):
    """Lower, the code would refuse its own database; two higher, it would claim one nobody has defined."""
    source = tmp_path / "schema_generation.py"
    source.write_text(f"SCHEMA_GENERATION = 3\n\nREADABLE_GENERATION = {readable}\n", encoding="utf-8")
    problems = checker.readable_problems(checker.code_generation(source), checker.readable_generation(source))
    assert (problems == []) is holds
    assert holds or f"READABLE_GENERATION 是 {readable}" in problems[0]


def test_the_recorded_digest_is_this_trees():
    record = json.loads(checker.RECORD.read_text(encoding="utf-8"))
    assert checker.verdict(record, checker.migration_digest(), checker.code_generation()) == []
