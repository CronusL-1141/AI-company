"""A prompt acknowledges exactly the delivered prefix of a name's unread mentions."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from aiteam.api.wake_push import observer
from aiteam.storage import repository
from aiteam.storage.connection import get_engine, get_session, init_db
from aiteam.storage.models import ChannelMessageModel
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import ChannelMessage, HarnessId, WakeDelivery, WakeStage

NOW = datetime(2026, 12, 12, 10, tzinfo=UTC)
PROJECT = "one"
CHANNEL = "team:delivery"
SESSION = "incoming"
READER = "agent-1"


@pytest.fixture
async def repo(tmp_path, monkeypatch, migrated_db):
    url = migrated_db(tmp_path / "turn.db")
    await init_db(url)
    monkeypatch.setattr(observer, "live", lambda: {HarnessId.CLAUDE_CODE})
    monkeypatch.setattr(observer, "live_for", lambda host: host == HarnessId.CLAUDE_CODE)
    yield StorageRepository(db_url=url)
    await get_engine(url).dispose()


async def message(repo, second, *, names=(READER,), written=True, project=PROJECT, channel=CHANNEL,
                  source="channel", idle=False):
    created = NOW + timedelta(seconds=second)
    msg = ChannelMessage(project_id=project, channel=channel, sender="peer", mentions=list(names),
                         content="hello", created_at=created)
    async with get_session(repo.db_url) as session:
        session.add(ChannelMessageModel.from_pydantic(msg))
    if written:
        for name in names:
            assert await WakePushStore(repo.db_url).record(WakeDelivery(
                message_id=msg.id, message_source=source, project_id=project, channel=channel,
                mention=name, target_harness=HarnessId.CLAUDE_CODE, target_session_id=SESSION,
                target_idle=idle, body_sent=True if source == "channel" else None,
                stage=WakeStage.WRITTEN, decided_at=created, transport_at=created,
            ))
    return msg


async def turn(repo, second=55):
    await observer.observe_turn(repo, "cc", SESSION, NOW + timedelta(seconds=second))


async def test_prefix_obeys_recipient_project_channel_and_timestamp_ties(repo):
    await message(repo, 0, written=False, project="other")
    await message(repo, 1, written=False, channel="team:other")
    await message(repo, 2, written=False, names=("agent-10", "@@agent-1"))
    first = await message(repo, 3, names=("@agent-1", "task-12345678"))
    await message(repo, 4)
    await message(repo, 4, written=False)
    await message(repo, 5)
    await turn(repo)
    for reader in (READER, "task-12345678"):
        assert (await repo.get_channel_cursor(reader, CHANNEL, PROJECT)).last_read_at == first.created_at
    assert await repo.get_channel_cursor(READER, CHANNEL, "other") is None
    assert await repo.get_channel_cursor(READER, "team:other", PROJECT) is None
    rows, _ = await repo.count_channel_unread(READER, PROJECT)
    assert {row["channel"]: row["count"] for row in rows} == {CHANNEL: 3, "team:other": 1}


async def test_undelivered_name_blocks_only_its_own_prefix(repo):
    await message(repo, 1, written=False)
    msg = await message(repo, 2, names=(READER, "@other"))
    await turn(repo)
    assert await repo.get_channel_cursor(READER, CHANNEL, PROJECT) is None
    assert (await repo.get_channel_cursor("other", CHANNEL, PROJECT)).last_read_at == msg.created_at


async def test_peer_pointer_cannot_advance_the_local_cursor(repo):
    await message(repo, 1, source="peer")
    await message(repo, 2)
    await turn(repo)
    assert await repo.get_channel_cursor(READER, CHANNEL, PROJECT) is None


async def test_codex_turn_cannot_ack_a_pointer_queued_before_upgrade(repo, monkeypatch):
    monkeypatch.setattr(observer, "live", lambda: {HarnessId.CODEX})
    monkeypatch.setattr(observer, "live_for", lambda host: host == HarnessId.CODEX)
    store = WakePushStore(repo.db_url)
    for second, body_sent in ((1, None), (2, True)):
        msg = await message(repo, second, written=False)
        assert await store.record(WakeDelivery(
            message_id=msg.id, message_source="channel", project_id=PROJECT,
            channel=CHANNEL, mention=READER, target_harness=HarnessId.CODEX, target_session_id=SESSION,
            stage=WakeStage.WRITTEN, decided_at=msg.created_at, transport_at=msg.created_at, body_sent=body_sent,
        ))
    await observer.observe_turn(repo, "codex", SESSION, NOW + timedelta(seconds=10))
    rows, count = await store.rows(session_id=SESSION, limit=2)
    # An unmarked turn cannot acknowledge the direct body either.
    assert count == 2 and [row.stage for row in rows] == ["written", "observed_turn"]
    assert await repo.get_channel_cursor(READER, CHANNEL, PROJECT) is None


async def test_cursor_failure_rolls_back_the_delivery_so_a_later_prompt_can_retry(repo, monkeypatch):
    msg = await message(repo, 1, names=(READER, "other"))
    original = repo.set_channel_cursor

    async def fail_after_write(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("simulated interruption after writing the cursor")

    with monkeypatch.context() as patch:
        patch.setattr(repo, "set_channel_cursor", fail_after_write)
        await turn(repo)
    rows, count = await WakePushStore(repo.db_url).rows(message_id=msg.id, limit=2)
    assert count == 2 and all(row.stage == WakeStage.WRITTEN and row.turn_at is None for row in rows)
    for reader in msg.mentions:
        assert await repo.get_channel_cursor(reader, CHANNEL, PROJECT) is None
    await turn(repo)
    for reader in msg.mentions:
        assert (await repo.get_channel_cursor(reader, CHANNEL, PROJECT)).last_read_at == msg.created_at


async def test_48_turns_never_move_the_cursor_back(repo, caplog):
    await message(repo, 1)
    last = await message(repo, 42, names=("@agent-1",))
    await asyncio.gather(*(turn(repo, second) for second in range(1, 49)))
    assert (await repo.get_channel_cursor(READER, CHANNEL, PROJECT)).last_read_at == last.created_at
    assert "turn observation failed" not in caplog.text
    await turn(repo, 2)
    assert (await repo.get_channel_cursor(READER, CHANNEL, PROJECT)).last_read_at == last.created_at


async def test_sender_waiting_for_a_connection_cannot_land_behind_the_watermark(repo, monkeypatch):
    """A second request sends and completes before the first obtains its database connection."""
    paused, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def delayed_session(url):
        if asyncio.current_task() is late:
            paused.set()
            await release.wait()
        async with get_session(url) as session:
            yield session

    def send(text):
        return repo.create_channel_message(CHANNEL, "peer", text, [READER], project_id=PROJECT)

    monkeypatch.setattr(repository, "get_session", delayed_session)
    late = asyncio.create_task(send("still waiting"))
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        early = await send("already delivered")
        await repo.set_channel_cursor(READER, CHANNEL, PROJECT, early.created_at)
    finally:
        release.set()
    assert (await late).created_at > early.created_at
    rows, _ = await repo.count_channel_unread(READER, PROJECT)
    assert [(row["count"], row["latest_excerpt"]) for row in rows] == [(1, "still waiting")]
