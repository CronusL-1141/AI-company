"""Four indexes nothing needs are not built on a new install and are dropped on upgrade.

Three are left prefixes of a composite index on the same table, which keeps serving
their lookups; one is on a column with a single value. Only the indexes go: the rows
stay, read back through a new repository, and each can be built again.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aiteam.storage.connection import _sqlite_migrate, close_db
from aiteam.storage.repository import StorageRepository

# Exactly what earlier versions built (from the models' index=True).
OLD_INDEXES = {
    "ix_events_type": "CREATE INDEX ix_events_type ON events (type)",
    "ix_agent_activities_agent_id": "CREATE INDEX ix_agent_activities_agent_id ON agent_activities (agent_id)",
    "ix_codex_usage_observations_source_id":
        "CREATE INDEX ix_codex_usage_observations_source_id ON codex_usage_observations (source_id)",
    "ix_codex_usage_observations_source_namespace":
        "CREATE INDEX ix_codex_usage_observations_source_namespace ON codex_usage_observations (source_namespace)",
}
# A lookup each dropped prefix used to serve, and the composite index that serves it now.
LOOKUPS = {
    "SELECT id FROM events WHERE type = 'cc.session_start'": "ix_events_type_timestamp",
    "SELECT id FROM agent_activities WHERE agent_id = 'a'": "ix_agent_activities_agent_time",
    "SELECT seq FROM codex_usage_observations WHERE source_id = 's'": "ix_codex_usage_observations_source_kind_seq",
}


def _indexes(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


def _plans(db_path: Path) -> dict[str, str]:
    with sqlite3.connect(db_path) as con:
        return {query: " | ".join(row[-1] for row in con.execute(f"EXPLAIN QUERY PLAN {query}")) for query in LOOKUPS}


async def _new_database(db_path: Path) -> StorageRepository:
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{db_path}")
    await repo.init_db()
    return repo


@pytest.mark.asyncio
async def test_a_new_install_builds_none_of_them(tmp_path: Path):
    db_path = tmp_path / "new.sqlite"
    await _new_database(db_path)
    await close_db()
    assert not _indexes(db_path) & set(OLD_INDEXES)
    for query, index in LOOKUPS.items():
        assert index in _plans(db_path)[query]


@pytest.mark.asyncio
async def test_an_upgrade_drops_them_and_keeps_the_rows(tmp_path: Path):
    db_path = tmp_path / "upgraded.sqlite"
    repo = await _new_database(db_path)
    await repo.create_event("cc.session_start", "session:kept", {"kept": True})
    await close_db()
    with sqlite3.connect(db_path) as con:  # the indexes as the last release left them
        for sql in OLD_INDEXES.values():
            con.execute(sql)
    assert set(OLD_INDEXES) <= _indexes(db_path)

    _sqlite_migrate(str(db_path))
    assert not _indexes(db_path) & set(OLD_INDEXES)
    _sqlite_migrate(str(db_path))  # a second start changes nothing
    assert not _indexes(db_path) & set(OLD_INDEXES)
    for query, index in LOOKUPS.items():
        assert index in _plans(db_path)[query]

    reopened = StorageRepository(db_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        found = await reopened.list_events(event_type="cc.session_start", source="session:kept", limit=5)
        assert [event.data for event in found] == [{"kept": True}]
    finally:
        await close_db()
