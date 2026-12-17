"""The event log and the agent activities are read through their time indexes.

Both grow with every tool call (about 1.5 million rows on one machine), so the pages that read
them must never walk the table: the overview took 13 seconds for its five latest events.
The model declares the indexes for new databases, startup adds them to old ones, and the
plan of the SQL production actually sends uses them.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event

from aiteam.storage import connection
from aiteam.storage.connection import _sqlite_migrate, close_db, get_engine
from aiteam.storage.models import AgentActivityModel, Base, EventModel
from aiteam.storage.repository import StorageRepository

INDEXES = {
    "ix_events_timestamp": "events (timestamp)",
    "ix_events_type_timestamp": "events (type, timestamp)",
    "ix_agent_activities_agent_time":
        "agent_activities (agent_id, timestamp, tool_name, status, duration_ms)",
    "ix_agent_activities_time": "agent_activities (timestamp, agent_id, status)",
}


def _present(db_path: Path) -> dict[str, str]:
    with sqlite3.connect(db_path) as con:
        rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'").fetchall()
    return {name: sql.split(" ON ", 1)[1] for name, sql in rows if name in INDEXES}


def _drop(db_path: Path) -> None:
    with sqlite3.connect(db_path) as con:
        for name in INDEXES:
            con.execute(f"DROP INDEX {name}")


@pytest.fixture
async def repo(tmp_path: Path):
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'log.sqlite'}")
    await repo.init_db()
    yield repo
    await close_db()


def test_new_database_gets_the_indexes_from_the_models(tmp_path: Path):
    db_path = tmp_path / "model-only.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine, tables=[EventModel.__table__, AgentActivityModel.__table__])
    engine.dispose()
    assert _present(db_path) == INDEXES


async def test_existing_database_gets_the_indexes_at_startup(repo, tmp_path: Path):
    db_path = tmp_path / "log.sqlite"
    await close_db()
    _drop(db_path)
    _sqlite_migrate(str(db_path))
    assert _present(db_path) == INDEXES
    _sqlite_migrate(str(db_path))
    assert _present(db_path) == INDEXES


async def test_an_index_that_cannot_be_built_is_reported_and_keeps_no_other_from_being_built(
    repo, tmp_path: Path, monkeypatch, caplog,
):
    db_path = tmp_path / "log.sqlite"
    await close_db()
    _drop(db_path)
    monkeypatch.setattr(
        connection, "INDEXES_TO_ENSURE", [("ix_broken", "events", "no_such_column"), *connection.INDEXES_TO_ENSURE])
    with caplog.at_level(logging.WARNING, logger=connection.__name__):
        _sqlite_migrate(str(db_path))
    assert _present(db_path) == INDEXES
    assert "ix_broken" in caplog.text


async def _plans(repo: StorageRepository, read) -> list[str]:
    """The plan of each query ``read`` sends, indexes and tables by name."""
    sent: list[tuple[str, tuple]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        sent.append((statement, tuple(parameters)))

    engine = get_engine(repo.db_url)
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        await read()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    async with engine.connect() as con:
        return [
            "\n".join(row[3] for row in (await con.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", args)).fetchall())
            for sql, args in sent
        ]


@pytest.mark.parametrize(("filters", "index"), [
    ({}, "ix_events_timestamp"),
    ({"event_type": "task.failed"}, "ix_events_type_timestamp"),
    ({"type_prefix": "task."}, "ix_events_type_timestamp"),
    ({"event_types": ["task.failed", "task.failure_analyzed"]}, "ix_events_type_timestamp"),
], ids=["latest", "one-type", "prefix", "several-types"])
async def test_the_latest_events_are_read_newest_first_from_an_index(repo, filters, index):
    [plan] = await _plans(repo, lambda: repo.list_events(limit=5, **filters))
    assert f"INDEX {index}" in plan
    assert "SCAN events\n" not in f"{plan}\n", "the whole log is read"


async def test_activity_statistics_are_counted_from_an_index_alone(repo):
    async def read() -> None:
        await repo.count_activities_by_tool()
        await repo.get_agent_productivity(limit=20)
        await repo.get_agent_productivity_summary()
        await repo.get_agent_utilization(limit=5, by_rate=True)

    plans = await _plans(repo, read)
    role_totals = (await _plans(repo, repo.aggregate_activity_stats_by_role))[0]
    for plan in [*plans, role_totals]:
        assert "agent_activities USING COVERING INDEX" in plan, plan


async def test_a_teams_latest_activities_are_picked_before_their_rows_are_read(repo):
    team = await repo.create_team("team", "coordinate")
    [plan] = await _plans(repo, lambda: repo.list_activities_by_team(team.id, limit=50))
    assert "COVERING INDEX ix_agent_activities_agent_time (agent_id=?)" in plan
    assert "SCAN agent_activities" not in plan
