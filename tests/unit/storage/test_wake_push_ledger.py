"""版本升级与台账写入都通过临时 SQLite 文件验证。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from aiteam.storage.connection import get_engine, init_db
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

NOW = datetime(2026, 12, 12, 3, tzinfo=UTC)


@pytest.fixture
async def ledger(tmp_path):
    path = tmp_path / "wake.sqlite"
    url = f"sqlite+aiosqlite:///{path}"
    yield path, url, WakePushStore(url)
    await get_engine(url).dispose()


async def test_transport_wrote_while_target_was_busy(ledger):
    _, url, store = ledger
    await init_db(url)
    row = WakeDelivery(
        message_id="message", message_source="channel", channel="dev", mention="target",
        stage=WakeStage.ATTEMPTED, decided_at=NOW, reserved_at=NOW,
    )
    assert await store.record(row)
    await store.finish(row.id, WakeStage.WRITTEN, at=NOW, target_idle=False)

    [saved], total = await store.rows(message_id=row.message_id, limit=1)
    assert total == 1
    assert saved.stage == "written"
    assert saved.target_idle is False


async def test_ledger_can_store_confirmed_delivery(ledger):
    _, url, store = ledger
    await init_db(url)
    row = WakeDelivery(
        message_id="message", message_source="channel", channel="dev", mention="target",
        target_harness=HarnessId.CLAUDE_CODE, target_session_id="claude-session",
        stage=WakeStage.DELIVERED, target_idle=True, decided_at=NOW, transport_at=NOW, turn_at=NOW,
    )
    assert await store.record(row)

    [saved], total = await store.rows(message_id=row.message_id, limit=1)
    assert total == 1
    assert saved.stage == "delivered"
    assert saved.target_idle is True


async def test_upgrade_leaves_historical_ledger_rows_intact(ledger):
    path, url, store = ledger
    await init_db(url)
    prior_outcomes = {("observed_turn", ""), ("read_confirmed", ""),
                      ("skipped", "api_ancestor"), ("skipped", "unknown_source")}
    for stage, reason in sorted(prior_outcomes):
        assert await store.record(WakeDelivery(
            message_id="legacy-message", message_source="channel", channel="dev", mention=reason or stage,
            stage=stage, reason=reason, decided_at=NOW,
        ))
    # 删掉新增列，得到升级前的台账表结构与已有行。
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN target_idle")
        connection.commit()

    await init_db(url)
    await init_db(url)

    rows, total = await store.rows(message_id="legacy-message", limit=10)
    assert total == 4
    assert {(row.stage, row.reason) for row in rows} == prior_outcomes
    assert all(row.target_idle is None and row.decided_at == NOW for row in rows)
