"""压缩检查点的部分索引 ``ix_events_compact_checkpoint`` 已下线：老库启动时删掉，新库不建，事件照留。

它唯一的读者（检查点读写路由）已随任务 96b711b2 下线；按 12-04 决策只删索引，不删任何
检查点事件（任务 056c4742）。老库用上一版建出的那条索引原句模拟，迁移跑两次验幂等，
事件经新开的仓储跨连接读回。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from aiteam.storage.connection import _sqlite_migrate, close_db
from aiteam.storage.models import Base, EventModel
from aiteam.storage.repository import StorageRepository
from aiteam.types import EventType

INDEX = "ix_events_compact_checkpoint"
CHECKPOINT_EVENT = EventType.SESSION_COMPACT_CHECKPOINT.value
# What the last releases built, at startup and from the model.
OLD_INDEX_SQL = (
    f"CREATE INDEX {INDEX} ON events (source, timestamp) WHERE type = 'session.compact_checkpoint'"
)


def _index_sql(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as con:
        row = con.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (INDEX,)).fetchone()
    return row[0] if row else None


def test_a_new_database_does_not_get_the_index(tmp_path: Path):
    db_path = tmp_path / "model-only.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(engine, tables=[EventModel.__table__])
    finally:
        engine.dispose()
    assert _index_sql(db_path) is None


@pytest.mark.asyncio
async def test_the_startup_migration_drops_the_index_and_keeps_the_events(tmp_path: Path):
    db_path = tmp_path / "events.sqlite"
    url = f"sqlite+aiosqlite:///{db_path}"
    repo = StorageRepository(db_url=url)
    await repo.init_db()
    await repo.create_event(CHECKPOINT_EVENT, "session:sid-old", {"trigger": "manual"})
    await close_db()
    with sqlite3.connect(db_path) as con:  # an old database: the index as the last release left it
        con.execute(f"DROP INDEX IF EXISTS {INDEX}")
        con.execute(OLD_INDEX_SQL)
    assert _index_sql(db_path) is not None

    _sqlite_migrate(str(db_path))
    assert _index_sql(db_path) is None
    _sqlite_migrate(str(db_path))  # idempotent: a second start is a no-op
    assert _index_sql(db_path) is None

    reopened = StorageRepository(db_url=url)
    try:
        found = await reopened.list_events(event_type=CHECKPOINT_EVENT, source="session:sid-old", limit=5)
        assert [event.data for event in found] == [{"trigger": "manual"}]
    finally:
        await close_db()
