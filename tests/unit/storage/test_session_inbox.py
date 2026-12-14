"""Session inbox behavior across transfers, time boundaries, and SQLite restarts."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, update

from aiteam.storage.connection import get_engine, get_session
from aiteam.storage.models import (
    ChannelMessageModel,
    ChannelSessionIdentityModel,
    ChannelSessionNameModel,
    ChannelSessionTaskModel,
)
from aiteam.storage.repository import StorageRepository
from aiteam.types import ChannelMessage, HarnessId

PROJECT = "inbox-project"
OTHER_PROJECT = "another-project"
CHANNEL = "team:work"
OTHER_CHANNEL = "team:handoff"
FIRST = datetime(2024, 7, 1, 10, tzinfo=UTC)
SECOND = FIRST + timedelta(minutes=1)
THIRD = SECOND + timedelta(minutes=1)
LAST = THIRD + timedelta(minutes=1)
TASK = "abcd1234-0000-4000-8000-000000000001"
DROPPED_TASK = "9876abcd-0000-4000-8000-000000000001"


@pytest.fixture
async def inbox(tmp_path):
    database = tmp_path / "inbox.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{database}")
    await repo.init_db()
    try:
        yield repo, database
    finally:
        await get_engine(repo.db_url).dispose()


async def _seed_session(repo, session_id, *, project=PROJECT, harness=HarnessId.CLAUDE_CODE,
                        current=None, old=(), tasks=(), dropped=()):
    async with get_session(repo.db_url) as session:
        session.add(ChannelSessionIdentityModel(session_id=session_id, project_id=project, harness=harness.value))
        names = [(f"{session_id}-default", "base"), *((name, "old") for name in old)]
        if current:
            names.append((current, "declared"))
        session.add_all([
            ChannelSessionNameModel(project_id=project, name=name, session_id=session_id, kind=kind)
            for name, kind in names
        ])
        session.add_all([
            ChannelSessionTaskModel(
                session_id=session_id, task_id=task, project_id=project,
                active=active, applied_at=FIRST, source="upgrade",
            )
            for ids, active in ((tasks, True), (dropped, False))
            for task in ids
        ])


async def _mail(repo, at, *mentions, project=PROJECT, channel=CHANNEL, content="正文"):
    async with get_session(repo.db_url) as session:
        session.add(ChannelMessageModel.from_pydantic(ChannelMessage(
            channel=channel, sender="post-office", project_id=project, created_at=at,
            mentions=list(mentions), content=content,
        )))


async def _counts(repo, reader="", *, project=PROJECT, session_id=""):
    rows, truncated, _ = await repo.count_inbox_unread(reader, project, session_id=session_id)
    assert not truncated
    return {row["channel"]: row["count"] for row in rows}


def _persisted(database, table):
    with closing(sqlite3.connect(database)) as connection:
        queries = {
            "messages": "SELECT * FROM channel_messages ORDER BY id",
            "cursors": "SELECT * FROM channel_read_cursors ORDER BY reader, channel, project_id",
        }
        return connection.execute(queries[table]).fetchall()


async def test_session_inbox_deduplicates_addresses_and_uses_each_address_watermark(inbox):
    repo, database = inbox
    # Given the same message addresses the current, default, and former names.
    await _seed_session(repo, "worker", current="today", old=("yesterday",))
    await _mail(repo, FIRST, "today", "@today", "@worker-default", "yesterday", content="合寄\n第二行")
    await _mail(repo, SECOND, "today", content="只寄给当前名")
    await _mail(repo, THIRD, "Today", "today-extra", "@@today")
    await _mail(repo, THIRD, "today", channel=OTHER_CHANNEL, content="另一个频道")
    await repo.set_channel_cursor("today", CHANNEL, PROJECT, SECOND)
    before = _persisted(database, "cursors")

    # When reading via any of the three names or via session identity.
    for reader, session_id in (("today", ""), ("worker-default", ""), ("yesterday", ""), ("", "worker")):
        rows, truncated, response_reader = await repo.count_inbox_unread(reader, PROJECT, session_id=session_id)
        assert response_reader == (reader or "today")
        assert not truncated
        assert [(row["channel"], row["count"], row["latest_excerpt"], row["latest_sender"]) for row in rows] == [
            (OTHER_CHANNEL, 1, "另一个频道", "post-office"),
            (CHANNEL, 1, "合寄", "post-office"),
        ]

    assert _persisted(database, "cursors") == before
    rows, _ = await repo.count_channel_unread("today", PROJECT)
    assert [(row["channel"], row["count"]) for row in rows] == [(OTHER_CHANNEL, 1)]


async def test_legacy_shared_and_task_mail_follows_harness_and_active_task(inbox):
    repo, database = inbox
    await _seed_session(repo, "worker", current="named", tasks=(TASK,), dropped=(DROPPED_TASK,))
    await _seed_session(repo, "peer")
    await _seed_session(repo, "codex", harness=HarnessId.CODEX, tasks=(TASK,))
    await _mail(repo, FIRST, "leader-cc")
    await _mail(repo, SECOND, "@task-abcd1234", "@leader-cc")
    await _mail(repo, THIRD, "task-9876abcd", "unclaimed")
    await _mail(repo, LAST, "leader-codex")
    original = _persisted(database, "messages")

    assert await _counts(repo, session_id="worker") == {CHANNEL: 2}
    assert await _counts(repo, session_id="peer") == {CHANNEL: 2}
    assert await _counts(repo, session_id="codex") == {CHANNEL: 2}
    assert await _counts(repo, "unclaimed", session_id="worker") == {CHANNEL: 1}

    cursor, advanced, names = await repo.ack_inbox("named", CHANNEL, PROJECT, SECOND)
    assert advanced and cursor.reader == "named"
    assert set(names) == {"named", "worker-default", "leader-cc", "task-abcd1234"}
    await get_engine(repo.db_url).dispose()

    assert await _counts(repo, session_id="worker") == {}
    assert await _counts(repo, session_id="peer") == {}
    assert await _counts(repo, session_id="codex") == {CHANNEL: 1}
    assert await _counts(repo, "unclaimed") == {CHANNEL: 1}
    assert {row[0] for row in _persisted(database, "cursors")} == {"leader-cc", "task-abcd1234"}
    assert _persisted(database, "messages") == original


async def test_ack_only_advances_names_with_unread_mail_through_the_boundary(inbox):
    repo, database = inbox
    await _seed_session(repo, "worker", current="today", old=("former", "future-only", "empty"))
    await repo.set_channel_cursor("today", CHANNEL, PROJECT, LAST)
    await _mail(repo, FIRST, "today")
    await _mail(repo, SECOND, "worker-default", "former")
    await _mail(repo, THIRD, "worker-default")
    await _mail(repo, THIRD, "@former")
    await _mail(repo, LAST, "future-only")
    await _mail(repo, FIRST, "empty", channel=OTHER_CHANNEL)

    cursor, advanced, names = await repo.ack_inbox("", CHANNEL, PROJECT, THIRD, session_id="worker")
    assert advanced and (cursor.reader, cursor.last_read_at) == ("today", LAST)
    assert {"worker-default", "former", "future-only", "empty"}.issubset(names)
    await get_engine(repo.db_url).dispose()

    assert await _counts(repo, session_id="worker") == {CHANNEL: 1, OTHER_CHANNEL: 1}
    for reader in ("worker-default", "former"):
        assert (await repo.get_channel_cursor(reader, CHANNEL, PROJECT)).last_read_at == THIRD
    for reader in ("future-only", "empty", "leader-cc"):
        assert await repo.get_channel_cursor(reader, CHANNEL, PROJECT) is None
    before = _persisted(database, "cursors")

    cursor, advanced, retried_names = await repo.ack_inbox("today", CHANNEL, PROJECT, SECOND)
    assert not advanced and cursor.last_read_at == LAST
    assert retried_names == names
    assert _persisted(database, "cursors") == before


async def test_explicit_unclaimed_reader_keeps_single_name_initialization(inbox):
    repo, _ = inbox
    await _seed_session(repo, "worker", current="named")
    await _mail(repo, FIRST, "named")

    assert await _counts(repo, "raw", session_id="worker") == {}
    cursor, advanced, names = await repo.ack_inbox("raw", CHANNEL, PROJECT, FIRST, session_id="worker")

    assert advanced and (cursor.reader, names) == ("raw", ("raw",))
    assert (await repo.get_channel_cursor("raw", CHANNEL, PROJECT)).last_read_at == FIRST
    assert await _counts(repo, session_id="worker") == {CHANNEL: 1}
    with pytest.raises(LookupError):
        await repo.count_inbox_unread("", OTHER_PROJECT, session_id="worker")
    with pytest.raises(LookupError):
        await repo.ack_inbox("", CHANNEL, PROJECT, FIRST, session_id="missing")


async def test_ack_waiting_on_transfer_resolves_new_ownership_and_keeps_project_scope(inbox):
    repo, _ = inbox
    await _seed_session(repo, "former", current="current", old=("handoff",))
    await _seed_session(repo, "claimant")
    await _seed_session(repo, "other", project=OTHER_PROJECT, current="handoff")
    await _mail(repo, FIRST, "handoff")
    await _mail(repo, SECOND, "handoff")
    await _mail(repo, SECOND, "former-default")
    await _mail(repo, SECOND, "handoff", project=OTHER_PROJECT)
    await repo.set_channel_cursor("handoff", CHANNEL, PROJECT, FIRST)
    waiting = asyncio.Event()
    engine = get_engine(repo.db_url).sync_engine

    def lock_requested(_conn, _cursor, statement, *_):
        if statement.startswith("BEGIN IMMEDIATE"):
            waiting.set()

    def names_read(_conn, _cursor, statement, *_):
        if "FROM channel_session_names" in statement:
            waiting.set()

    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            async with get_session(repo.db_url) as transfer:
                await transfer.execute(update(ChannelSessionNameModel).where(
                    ChannelSessionNameModel.project_id == PROJECT,
                    ChannelSessionNameModel.name == "handoff",
                ).values(session_id="claimant", kind="declared"))
                event.listen(engine, "before_cursor_execute", lock_requested)
                event.listen(engine, "after_cursor_execute", names_read)
                try:
                    ack = group.create_task(repo.ack_inbox("", CHANNEL, PROJECT, SECOND, session_id="former"))
                    await waiting.wait()
                finally:
                    event.remove(engine, "before_cursor_execute", lock_requested)
                    event.remove(engine, "after_cursor_execute", names_read)
            other = group.create_task(repo.ack_inbox("", CHANNEL, OTHER_PROJECT, SECOND, session_id="other"))
    assert ack.result()[1] and "handoff" not in ack.result()[2]
    assert other.result()[1]
    await get_engine(repo.db_url).dispose()

    assert await _counts(repo, session_id="former") == {}
    assert await _counts(repo, session_id="claimant") == {CHANNEL: 1}
    assert await _counts(repo, project=OTHER_PROJECT, session_id="other") == {}
    assert (await repo.get_channel_cursor("handoff", CHANNEL, PROJECT)).last_read_at == FIRST


async def test_arrivals_are_deduplicated_after_since_independently_of_ack(inbox):
    repo, _ = inbox
    await _seed_session(repo, "worker", current="new", old=("old",))
    await _mail(repo, FIRST, "new")
    await _mail(repo, SECOND, "new", "@old")
    await _mail(repo, THIRD, "worker-default")
    await _mail(repo, THIRD, "old", project=OTHER_PROJECT)
    await _mail(repo, THIRD, "old-extra", "@@old", "Old")
    await repo.set_channel_cursor("new", CHANNEL, PROJECT, THIRD)
    await repo.set_channel_cursor("old", CHANNEL, PROJECT, THIRD)
    await repo.set_channel_cursor("worker-default", CHANNEL, PROJECT, THIRD)

    assert await repo.count_new_inbox_mentions_since("", PROJECT, None, session_id="worker") == 0
    assert await repo.count_new_inbox_mentions_since("old", PROJECT, FIRST) == 2
    assert await repo.count_new_inbox_mentions_since("", PROJECT, SECOND, session_id="worker") == 1
    assert await _counts(repo, session_id="worker") == {}


async def test_inbox_limit_applies_to_unique_unread_messages(inbox, monkeypatch):
    from aiteam.storage import repository

    repo, _ = inbox
    monkeypatch.setattr(repository, "_MENTION_SCAN_CAP", 2)
    await _seed_session(repo, "worker", current="today", old=("yesterday",))
    await _mail(repo, FIRST, "yesterday", channel=OTHER_CHANNEL)
    await _mail(repo, SECOND, "yesterday", "worker-default", "today")
    await _mail(repo, THIRD, "today")
    await _mail(repo, LAST, "today")
    await repo.set_channel_cursor("today", CHANNEL, PROJECT, LAST)

    assert await _counts(repo, session_id="worker") == {CHANNEL: 1, OTHER_CHANNEL: 1}
    await _mail(repo, LAST, "yesterday")
    channels, truncated, _ = await repo.count_inbox_unread("today", PROJECT)
    assert truncated
    assert [(row["channel"], row["count"]) for row in channels] == [(CHANNEL, 2)]


async def test_name_unread_and_unclaimed_inbox_share_the_unread_limit(inbox, monkeypatch):
    from aiteam.storage import repository

    repo, _ = inbox
    monkeypatch.setattr(repository, "_MENTION_SCAN_CAP", 2)
    await _mail(repo, FIRST, "unclaimed", "@unclaimed", "another", content="较早未读")
    await _mail(repo, SECOND, "unclaimed", content="较新未读")
    await _mail(repo, THIRD, "unclaimed", channel=OTHER_CHANNEL)
    await _mail(repo, LAST, "@unclaimed", channel=OTHER_CHANNEL)
    await _mail(repo, LAST, channel=OTHER_CHANNEL)
    await repo.set_channel_cursor("unclaimed", OTHER_CHANNEL, PROJECT, LAST)
    await get_engine(repo.db_url).dispose()

    rows, truncated, reader = await repo.count_inbox_unread("unclaimed", PROJECT)
    assert reader == "unclaimed"
    assert not truncated
    assert [(row["channel"], row["count"], row["latest_excerpt"]) for row in rows] == [
        (CHANNEL, 2, "较新未读"),
    ]
    assert await repo.count_channel_unread("unclaimed", PROJECT) == (rows, truncated)

    await _mail(repo, LAST, "unclaimed", content="第 3 条未读")
    rows, truncated, _ = await repo.count_inbox_unread("unclaimed", PROJECT)
    assert truncated
    assert [(row["channel"], row["count"], row["latest_excerpt"]) for row in rows] == [
        (CHANNEL, 2, "第 3 条未读"),
    ]
    assert await repo.count_channel_unread("unclaimed", PROJECT) == (rows, truncated)
