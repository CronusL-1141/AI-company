"""版本升级与台账写入都通过临时 SQLite 文件验证。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from aiteam.storage.connection import get_engine, init_db
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

NOW = datetime(2026, 12, 12, 3, tzinfo=UTC)
DELIVERY_SOURCES = frozenset({"channel", "alt-local"})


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
    await store.finish_many([row.id], WakeStage.WRITTEN, at=NOW, target_idle=False, body_sent=True)

    [saved], total = await store.rows(message_id=row.message_id, limit=1)
    assert total == 1
    assert saved.stage == "written"
    assert saved.target_idle is False
    assert saved.body_sent is True


async def test_ledger_can_store_confirmed_delivery(ledger):
    _, url, store = ledger
    await init_db(url)
    row = WakeDelivery(
        message_id="message", message_source="channel", channel="dev", mention="target",
        target_harness=HarnessId.CLAUDE_CODE, target_session_id="claude-session",
        stage=WakeStage.DELIVERED, target_idle=True, body_sent=True, decided_at=NOW, transport_at=NOW, turn_at=NOW,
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
                      ("skipped", "api_ancestor"), ("skipped", "unknown_source"), ("skipped", "wait_in_flight")}
    for stage, reason in sorted(prior_outcomes):
        assert await store.record(WakeDelivery(
            message_id="legacy-message", message_source="channel", channel="dev", mention=reason or stage,
            stage=stage, reason=reason, decided_at=NOW,
        ))
    # 删掉新增列，得到升级前的台账表结构与已有行。
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN target_idle")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN codex_route")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN merged_into")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN codex_wake_id")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN queue_item_id")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN sender_session_id")
        connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN target_window_id")
        connection.commit()

    await init_db(url)
    await init_db(url)

    rows, total = await store.rows(message_id="legacy-message", limit=10)
    assert total == len(prior_outcomes)
    assert {(row.stage, row.reason) for row in rows} == prior_outcomes
    assert all(row.target_idle is None and row.decided_at == NOW for row in rows)
    assert all(row.codex_wake_id is None and row.queue_item_id is None for row in rows)
    assert all(row.codex_route == "" and row.merged_into is None for row in rows)
    assert all(row.sender_session_id is None and row.target_window_id is None for row in rows)


@pytest.mark.parametrize("seconds,expected", [(10, "observed_turn"), (61, "written")])
async def test_w1_codex_pointer_stays_a_pointer_after_upgrade(ledger, seconds, expected):
    path, url, store = ledger
    await init_db(url)
    assert await store.record(WakeDelivery(
        message_id="w1-pointer", message_source="channel", project_id="project", channel="team:dev",
        mention="target", target_harness=HarnessId.CODEX, target_session_id="thread",
        stage=WakeStage.WRITTEN, decided_at=NOW, transport_at=NOW,
    ))
    with closing(sqlite3.connect(path)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(channel_wake_deliveries)")}
        if "body_sent" in columns:
            connection.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN body_sent")

    await init_db(url)
    await init_db(url)
    turn = NOW + timedelta(seconds=seconds)
    assert await store.record_turn("thread", turn, observed_within_s=60, delivery_sources=DELIVERY_SOURCES) == set()
    [saved], _ = await store.rows(message_id="w1-pointer", limit=1)
    assert (saved.stage, saved.turn_at, saved.body_sent) == (expected, turn, None)
    assert await store.codex_wakes("project", DELIVERY_SOURCES, limit=1) == ([], 0)
    [history], total = await store.codex_wakes("project", DELIVERY_SOURCES, message_id=saved.message_id, limit=1)
    assert total == 1
    assert history == saved


@pytest.mark.parametrize(
    "source,harness,idle,body_sent,seconds,stage",
    [
        pytest.param("channel", HarnessId.CLAUDE_CODE, True, True, 60, "delivered", id="idle-at-60s"),
        pytest.param("channel", HarnessId.CLAUDE_CODE, True, True, 61, "written", id="idle-after-60s"),
        pytest.param("channel", HarnessId.CLAUDE_CODE, False, True, 1800, "delivered", id="busy-no-deadline"),
        pytest.param("channel", HarnessId.CLAUDE_CODE, None, None, 10, "observed_turn", id="historical-cc"),
        pytest.param("channel", HarnessId.CODEX, None, True, 1800, "written", id="codex-needs-receipt"),
        pytest.param("alt-local", HarnessId.CODEX, None, True, 1800, "written", id="configured-source"),
        pytest.param("peer", HarnessId.CODEX, None, None, 10, "observed_turn", id="lan-keeps-observation"),
        pytest.param("peer", HarnessId.CODEX, None, True, 61, "written", id="source-also-required"),
    ],
)
async def test_first_turn_confirms_only_eligible_writes(ledger, source, harness, idle, body_sent, seconds, stage):
    _, url, store = ledger
    await init_db(url)
    row = WakeDelivery(
        message_id="message", message_source=source, project_id="project", channel="team:dev", mention="task:ABC",
        target_harness=harness, target_session_id="thread", target_idle=idle, body_sent=body_sent,
        stage=WakeStage.WRITTEN, decided_at=NOW, transport_at=NOW,
    )
    await store.record(row)
    options = {"observed_within_s": 60, "delivery_sources": DELIVERY_SOURCES}
    assert not await store.record_turn("thread", NOW - timedelta(seconds=1), **options)

    turn = NOW + timedelta(seconds=seconds)
    delivered = await store.record_turn("thread", turn, **options)
    assert delivered == ({("project", "team:dev", "task:ABC")} if stage == "delivered" else set())
    assert not await store.record_turn("thread", turn + timedelta(minutes=1), **options)
    [saved], _ = await store.rows(message_id=row.message_id, limit=1)
    direct_codex = harness == HarnessId.CODEX and body_sent and source in DELIVERY_SOURCES
    assert (saved.stage, saved.turn_at) == (stage, None if direct_codex else turn)


async def test_read_records_evidence_without_deciding_delivery(ledger):
    _, url, store = ledger
    await init_db(url)
    for source, body_sent in (("channel", True), ("peer", None)):
        await store.record(WakeDelivery(
            message_id="message", message_source=source, project_id="project", channel="team:dev", mention="name",
            target_harness=HarnessId.CODEX, target_session_id="thread", body_sent=body_sent,
            stage=WakeStage.WRITTEN, decided_at=NOW, transport_at=NOW,
        ))

    read_at = NOW + timedelta(seconds=5)
    await store.record_read(None, "team:dev", "thread", HarnessId.CODEX, read_at,
                            now=read_at, delivery_sources=DELIVERY_SOURCES)

    async def rows():
        saved, _ = await store.rows(message_id="message", limit=2)
        return {row.message_source: (row.stage, row.read_at) for row in saved}

    assert await rows() == {"channel": ("written", read_at), "peer": ("read_confirmed", read_at)}
    turn = read_at + timedelta(seconds=5)
    assert not await store.record_turn("thread", turn, observed_within_s=60, delivery_sources=DELIVERY_SOURCES)
    assert await rows() == {"channel": ("written", read_at), "peer": ("read_confirmed", read_at)}


async def test_read_updates_preserve_the_historical_sent_time(ledger):
    path, url, store = ledger
    await init_db(url)
    read_at = NOW + timedelta(seconds=5)
    await store.record_read("project", "team:dev", "thread", HarnessId.CODEX, NOW,
                            now=NOW, delivery_sources=DELIVERY_SOURCES)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE channel_wake_bindings SET sent_at = ?", (NOW.replace(tzinfo=None).isoformat(" "),))

    await store.record_read("project", "team:dev", "thread", HarnessId.CODEX, read_at,
                            now=read_at, delivery_sources=DELIVERY_SOURCES)
    await store.record_read("project", "team:dev", "thread", HarnessId.CODEX, NOW,
                            now=NOW, delivery_sources=DELIVERY_SOURCES)
    binding = await store.binding("project", "team:dev", "thread")
    assert binding is not None and (binding.sent_at, binding.read_at) == (NOW, read_at)


async def test_one_failed_alias_update_rolls_back_all_transport_outcomes(ledger):
    path, url, store = ledger
    await init_db(url)
    aliases = [
        WakeDelivery(
            message_id="message", message_source="channel", channel="team:dev", mention=mention,
            stage=WakeStage.ATTEMPTED, decided_at=NOW, reserved_at=NOW,
        )
        for mention in ("first", "second")
    ]
    for row in aliases:
        assert await store.record(row)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("""
            CREATE TRIGGER fail_second_alias BEFORE UPDATE ON channel_wake_deliveries
            WHEN NEW.mention = 'second' BEGIN SELECT RAISE(ABORT, 'failed alias write'); END
        """)

    row_ids = [row.id for row in aliases]
    with pytest.raises(IntegrityError, match="failed alias write"):
        await store.finish_many(row_ids, WakeStage.WRITTEN, at=NOW, target_idle=True, body_sent=True)
    rows, _ = await store.rows(message_id="message", limit=2)
    assert {(row.stage, row.target_idle, row.body_sent) for row in rows} == {("attempted", None, None)}

    with closing(sqlite3.connect(path)) as connection:
        connection.execute("DROP TRIGGER fail_second_alias")
    await store.finish_many(row_ids, WakeStage.WRITTEN, at=NOW, target_idle=True, body_sent=True)
    rows, _ = await store.rows(message_id="message", limit=2)
    assert {(row.stage, row.target_idle, row.body_sent, row.transport_at) for row in rows} == {
        ("written", True, True, NOW),
    }
