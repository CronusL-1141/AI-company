"""The history backfill rebuilds what the hook records, from the activity rows alone.

A session is driven through the real hook endpoint, which records its dispatches,
wakes and handbacks. Those records are then removed, as for history from before the
hook existed, and scripts/backfill_agent_dispatches.py rebuilds them from the
activity log: same ids, kinds, subjects and titles, nothing twice.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from compressed_rows import compress_rows

from ._lane_world import _busy_session, _rows, make_world

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backfill_agent_dispatches.py"
FIELDS = "id, session_id, kind, subject_host_id, caller_agent_id, title, model, source"


@pytest.fixture()
def world(hook_server, tmp_path):
    return make_world(hook_server, tmp_path)


@pytest.fixture(scope="module")
def backfill():
    spec = importlib.util.spec_from_file_location("backfill_agent_dispatches", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(backfill, capsys, database: Path, *args: str) -> tuple[int, dict]:
    code = backfill.main(["--db", str(database), *args])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else {}


def _execute(database: Path, sql: str) -> None:
    con = sqlite3.connect(database, timeout=5)
    with con:
        con.execute(sql)
    con.close()


@pytest.mark.parametrize("form", ["text", "compressed"])
def test_backfill_rebuilds_the_hook_records_once(world, backfill, capsys, form):
    _busy_session(world)
    database = world["database"]
    if form == "compressed":
        assert compress_rows(database)
    recorded = {row[0]: row for row in _rows(database, f"SELECT {FIELDS} FROM agent_dispatches")}
    assert len(recorded) == 7 and {row[-1] for row in recorded.values()} == {"hook"}
    _execute(database, "DELETE FROM agent_dispatches")

    code, plan = _run(backfill, capsys, database)
    assert code == 0 and plan["mode"] == "dry-run" and plan["to_write"] == 7
    assert plan["to_write_by_kind"] == {"dispatch/claude-code": 4, "handback/claude-code": 2, "wake/claude-code": 1}
    assert plan["subject_known_agent"] == "6/6 (100.0%)"
    assert plan["cc_subagents_with_dispatch"] == "3/4 (75.0%)"  # the stripped dispatch pairs by time
    assert _rows(database, "SELECT COUNT(*) FROM agent_dispatches") == [(0,)]

    code, applied = _run(backfill, capsys, database, "--apply")
    assert code == 0 and applied["inserted"] == 7
    rebuilt = {row[0]: row for row in _rows(database, f"SELECT {FIELDS} FROM agent_dispatches")}
    assert set(rebuilt) == set(recorded)
    for record_id, row in rebuilt.items():
        assert row[:-1] == recorded[record_id][:-1] and row[-1] == "backfill"

    code, again = _run(backfill, capsys, database, "--apply")
    assert code == 0 and again["inserted"] == 0 and again["already_recorded"] == 7


def test_backfill_leaves_what_the_hook_wrote(world, backfill, capsys):
    _busy_session(world)
    database = world["database"]
    _execute(database, "DELETE FROM agent_dispatches WHERE kind = 'handback'")
    code, applied = _run(backfill, capsys, database, "--apply")
    assert code == 0 and applied["inserted"] == 2 and applied["already_recorded"] == 5
    assert _rows(database, "SELECT source, COUNT(*) FROM agent_dispatches GROUP BY source ORDER BY source") == [
        ("backfill", 2), ("hook", 5)]


def test_backfill_refuses_an_unknown_clock_or_a_missing_table(world, backfill, capsys):
    _busy_session(world)
    database = world["database"]
    _execute(database, "PRAGMA user_version = 0")
    assert _run(backfill, capsys, database)[0] == 2
    _execute(database, f"PRAGMA user_version = {backfill.UTC_MARKER}")
    _execute(database, "DROP TABLE agent_dispatches")
    code, plan = _run(backfill, capsys, database)
    assert code == 0 and plan["to_write"] == 7  # a dry run reads without the table
    assert _run(backfill, capsys, database, "--apply")[0] == 2
