"""One-shot tool hints on persisted Codex pointer groups."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import timedelta

import pytest
from sqlalchemy import event, text

from aiteam.storage import wake_push
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.connection import begin_write, get_engine, get_session, init_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import ChannelSessionIdentity, HarnessId, WakeDelivery, WakeStage

PROJECT = "project"
THREAD = "thread"
WINDOW = "orca-window"


@pytest.fixture
async def ledger(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'wake.sqlite'}"
    await init_db(url)
    yield url, WakePushStore(url)
    await get_engine(url).dispose()


@pytest.fixture
def unregistered_claim(ledger, monkeypatch):
    # A loaded runner can spend the 80 ms optional lookup budget between
    # awaits. Keep the data assertions separate from the timeout test below.
    monkeypatch.setattr(wake_push, "_HINT_QUERY_TIMEOUT_S", 2.0)
    return ledger


@pytest.fixture
async def claim_rules(unregistered_claim):
    url, _ = unregistered_claim
    identity = ChannelSessionIdentity(
        session_id=THREAD, project_id=PROJECT, harness=HarnessId.CODEX, base_name="target",
    )
    assert await ChannelIdentityStore(url).create(identity) == "created"
    return unregistered_claim


async def _mention(url, *, channel="team:dev", project=PROJECT, thread=THREAD, window=WINDOW,
                   mentions=("target",), pending=True):
    message = await StorageRepository(db_url=url).create_channel_message(
        channel, "sender", "channel text", list(mentions), project_id=project,
    )
    return [
        WakeDelivery(
            message_id=message.id, message_source="channel", project_id=project, channel=channel,
            mention=mention, kind="name", target_harness=HarnessId.CODEX, target_session_id=thread,
            target_window_id=window, stage=WakeStage.ATTEMPTED, reserved_at=message.created_at,
            decided_at=message.created_at, codex_wake_id=message.id, codex_hint_pending=pending,
        )
        for mention in mentions
    ]


async def test_tool_hint_claims_only_new_unread_messages_and_keeps_pointer_pending(claim_rules):
    url, store = claim_rules
    # Given two unread messages, one with aliases, pending in one cross-channel submission.
    root = await _mention(url, mentions=("target", "alias"))
    review, = await _mention(url, channel="team:review")
    root_ids, _ = await store.reserve_codex(root)
    assert await store.reserve_codex([review]) == ([review.id], root[0].message_id)

    # When a tool finishes, its one hint uses the starting channel and counts messages.
    now = review.decided_at
    assert await store.claim_codex_hint(PROJECT, THREAD, now=now, window_id=WINDOW) == (
        "team:dev", root[0].codex_wake_id, 2, "target", PROJECT,
    )
    assert await WakePushStore(url).claim_codex_hint(PROJECT, THREAD, now=now, window_id=WINDOW) is None

    # Then the hint leaves native enqueue, prompt confirmation and channel cursors intact.
    repo = StorageRepository(db_url=url)
    assert await repo.get_channel_cursor("target", "team:dev", PROJECT) is None
    rows, total = await store.rows(project_id=PROJECT, limit=10)
    assert total == 3
    outcomes = {
        (row.stage, row.codex_route, row.queue_item_id, row.turn_at, row.read_at, row.body_sent) for row in rows
    }
    assert outcomes == {("attempted", "pending", None, None, None, False)}
    assert {row.codex_hint_pending for row in rows} == {False}
    assert all("codex_hint_pending" not in row.model_dump() for row in rows)

    # A queued pointer can still merge newer messages and get another hint for only that batch.
    await store.finish_many(root_ids, WakeStage.WRITTEN, at=now, codex_route="queue_only", queue_item_id="item")
    later, = await _mention(url, channel="team:review")
    assert await store.reserve_codex([later]) == ([later.id], root[0].message_id)
    now += timedelta(minutes=10) - timedelta(seconds=1)
    assert await store.claim_codex_hint(PROJECT, THREAD, now=now, window_id=WINDOW) == (
        "team:dev", root[0].codex_wake_id, 1, "target", PROJECT,
    )
    [saved], _ = await store.rows(message_id=later.message_id, limit=1)
    assert (saved.stage, saved.queue_item_id, saved.turn_at, saved.read_at, saved.body_sent) == (
        "written", "item", None, None, False,
    )


async def test_tool_hint_retires_the_same_overdue_group_as_a_new_mention(claim_rules):
    url, store = claim_rules
    root, = await _mention(url)
    await store.reserve_codex([root])
    await store.finish_many([root.id], WakeStage.WRITTEN, at=root.decided_at, codex_route="queue_only")
    deadline = root.decided_at + timedelta(minutes=10)

    assert await store.claim_codex_hint(PROJECT, THREAD, now=deadline, window_id=WINDOW) is None

    replacement, = await _mention(url)
    replacement = replacement.model_copy(update={"decided_at": deadline, "reserved_at": deadline})
    assert await store.reserve_codex([replacement]) == ([replacement.id], None)
    assert await store.claim_codex_hint(PROJECT, THREAD, now=deadline, window_id=WINDOW) == (
        replacement.channel, replacement.codex_wake_id, 1, "target", PROJECT,
    )
    [old], _ = await store.rows(message_id=root.message_id, limit=1)
    assert old.turn_at is None and old.codex_hint_pending is True


async def test_tool_hint_honors_manual_ack_of_one_alias_without_losing_other_messages(claim_rules):
    url, store = claim_rules
    root = await _mention(url, mentions=("target", "@alias"))
    unread, = await _mention(url, channel="team:review")
    await store.reserve_codex(root)
    await store.reserve_codex([unread])
    repo = StorageRepository(db_url=url)
    await repo.set_channel_cursor("alias", "team:dev", PROJECT, root[0].decided_at)

    result = await store.claim_codex_hint(PROJECT, THREAD, now=unread.decided_at, window_id=WINDOW)
    assert result == ("team:dev", root[0].codex_wake_id, 1, "target", PROJECT)
    assert await store.claim_codex_hint(PROJECT, THREAD, now=unread.decided_at, window_id=WINDOW) is None
    [ack, unread_alias], _ = await store.rows(message_id=root[0].message_id, limit=2)
    assert ack.channel_acknowledged and unread_alias.channel_acknowledged
    assert ack.codex_hint_pending is True and unread_alias.codex_hint_pending is True
    assert await repo.get_channel_cursor("target", "team:dev", PROJECT) is None


async def test_new_alias_for_already_hinted_message_does_not_add_to_next_batch(claim_rules):
    url, store = claim_rules
    root, late_alias = await _mention(url, mentions=("target", "alias"))
    await store.reserve_codex([root])
    assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) == (
        "team:dev", root.codex_wake_id, 1, "target", PROJECT,
    )
    assert await store.reserve_codex([late_alias]) == ([late_alias.id], root.message_id)
    following, = await _mention(url, channel="team:review")
    await store.reserve_codex([following])
    assert await store.claim_codex_hint(PROJECT, THREAD, now=following.decided_at, window_id=WINDOW) == (
        "team:dev", root.codex_wake_id, 1, "target", PROJECT,
    )


async def test_tool_hint_resolves_project_in_the_ledger_query_and_requires_the_same_window(unregistered_claim):
    url, store = unregistered_claim
    root, = await _mention(url)
    sibling, = await _mention(url, project="other")
    next_window, = await _mention(url, window="replacement")
    await store.reserve_codex([root])
    await store.reserve_codex([sibling])
    assert await store.reserve_codex([next_window]) == ([next_window.id], root.message_id)
    now = next_window.decided_at
    assert await store.claim_codex_hint("unknown", THREAD, now=now, window_id=WINDOW) is None
    assert await store.claim_codex_hint(PROJECT, "subagent", now=now, window_id=WINDOW) is None
    assert await store.claim_codex_hint(PROJECT, THREAD, now=now, window_id="replacement") is None
    assert await store.claim_codex_hint(None, THREAD, now=now, window_id=WINDOW) is None

    # An explicit project still cannot produce an ACK instruction without a verified session.
    assert await store.claim_codex_hint(PROJECT, THREAD, now=now, window_id=WINDOW) is None
    identity = ChannelSessionIdentity(
        session_id=THREAD, project_id=PROJECT, harness=HarnessId.CODEX, base_name="target",
    )
    assert await ChannelIdentityStore(url).create(identity) == "created"
    assert await store.claim_codex_hint(None, THREAD, now=now, window_id=WINDOW) == (
        "team:dev", root.codex_wake_id, 1, "target", PROJECT,
    )
    assert await store.claim_codex_hint(None, THREAD, now=now, window_id=WINDOW) is None
    [saved], _ = await store.rows(message_id=next_window.message_id, limit=1)
    assert saved.target_window_id == WINDOW and saved.codex_hint_pending is None


@pytest.mark.parametrize(("route", "pending"), [
    pytest.param("direct", None, id="old-cli-body"),
    pytest.param("queue_only", None, id="legacy-queue"),
    pytest.param("steer", True, id="shared-steer"),
    pytest.param("queue", True, id="shared-queue"),
])
async def test_tool_hint_rejects_other_transport_groups(claim_rules, route, pending):
    url, store = claim_rules
    root, = await _mention(url, pending=pending)
    if route == "direct":
        await store.record(root)
        await store.finish_many([root.id], WakeStage.WRITTEN, at=root.decided_at, body_sent=True)
    else:
        await store.reserve_codex([root])
        await store.finish_many([root.id], WakeStage.WRITTEN, at=root.decided_at, codex_route=route)
    assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) is None
    if route == "queue_only":
        member, = await _mention(url)
        assert await store.reserve_codex([member]) == ([member.id], root.message_id)
        assert await store.claim_codex_hint(PROJECT, THREAD, now=member.decided_at, window_id=WINDOW) is None
        [saved], _ = await store.rows(message_id=member.message_id, limit=1)
        assert saved.codex_hint_pending is None


async def test_tool_hint_drops_an_abandoned_reservation_and_honors_native_intake(claim_rules):
    url, store = claim_rules
    root, = await _mention(url)
    await store.reserve_codex([root])
    later = root.decided_at + timedelta(hours=1)
    assert await store.claim_codex_hint(PROJECT, THREAD, now=later, window_id=WINDOW) is None

    replacement, = await _mention(url)
    replacement = replacement.model_copy(update={"decided_at": later, "reserved_at": later})
    assert await store.reserve_codex([replacement]) == ([replacement.id], None)
    async with get_session(url) as session:
        assert await store.confirm_codex_prompt(
            session, THREAD, replacement.codex_wake_id, later, frozenset({"channel"}), project_id=PROJECT,
        ) == (set(), (PROJECT, replacement.channel, 1))
    assert await WakePushStore(url).claim_codex_hint(PROJECT, THREAD, now=later, window_id=WINDOW) is None


async def test_concurrent_tool_hints_only_claim_once_even_after_restart(claim_rules, monkeypatch):
    url, store = claim_rules
    root = await _mention(url, mentions=("target", "alias"))
    await store.reserve_codex(root)
    await get_engine(url).dispose()

    # Deadline behavior has its own test. Here both contenders must reach SQLite
    # before the blocker releases, even if a loaded runner delays their reads.
    monkeypatch.setattr(wake_push, "_HINT_LOCK_WAIT_S", 1)
    sync_engine = get_engine(url).sync_engine
    contenders = asyncio.Event()
    attempts = 0

    def observe_write(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal attempts
        if statement == "BEGIN IMMEDIATE":
            attempts += 1
            if attempts == 2:
                contenders.set()

    async with get_session(url) as first, get_session(url) as second, get_session(url) as third:
        for session in (first, second, third):
            await session.execute(text("SELECT 1"))

    async with asyncio.TaskGroup() as tasks:
        async with get_session(url) as blocker:
            await begin_write(blocker)
            event.listen(sync_engine, "before_cursor_execute", observe_write)
            try:
                # Explicit and inferred projects resolve to the same ledger
                # group. Concurrent copies of each lookup coalesce.
                claims = [
                    tasks.create_task(WakePushStore(url).claim_codex_hint(
                        project, THREAD, now=root[0].decided_at, window_id=WINDOW,
                    ))
                    for project in [PROJECT, None] * 24
                ]
                await asyncio.wait_for(contenders.wait(), timeout=2)
            finally:
                event.remove(sync_engine, "before_cursor_execute", observe_write)

    assert attempts == 2
    assert [task.result() for task in claims if task.result() is not None] == [
        ("team:dev", root[0].codex_wake_id, 1, "target", PROJECT),
    ]
    await get_engine(url).dispose()
    assert await WakePushStore(url).claim_codex_hint(
        PROJECT, THREAD, now=root[0].decided_at, window_id=WINDOW,
    ) is None


async def test_default_deadline_cancels_a_stalled_read_without_spending_the_hint(ledger, monkeypatch):
    url, store = ledger
    root, = await _mention(url)
    await store.reserve_codex([root])
    cancelled = asyncio.Event()

    @asynccontextmanager
    async def stalled_read(_db_url):
        try:
            await asyncio.Event().wait()
            yield
        finally:
            cancelled.set()

    with monkeypatch.context() as stall:
        stall.setattr(wake_push, "get_session", stalled_read)
        async with asyncio.timeout(3):
            assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) is None
    assert cancelled.is_set()
    [pending], _ = await store.rows(message_id=root.message_id, limit=1)
    assert pending.codex_hint_pending is True


async def test_lock_timeout_keeps_hint_available_and_empty_query_never_takes_write_lock(claim_rules):
    url, store = claim_rules
    root, = await _mention(url)
    await store.reserve_codex([root])
    statements = []
    sync_engine = get_engine(url).sync_engine

    def observe_query(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    async with get_session(url) as blocker:
        await begin_write(blocker)
        event.listen(sync_engine, "before_cursor_execute", observe_query)
        try:
            assert await store.claim_codex_hint("unknown", THREAD, now=root.decided_at, window_id=WINDOW) is None
            assert sum("SELECT" in statement for statement in statements) == 1
            assert "BEGIN IMMEDIATE" not in statements
            assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) is None
            assert "BEGIN IMMEDIATE" in statements
        finally:
            event.remove(sync_engine, "before_cursor_execute", observe_query)

    assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) == (
        "team:dev", root.codex_wake_id, 1, "target", PROJECT,
    )


async def test_old_candidates_remain_unknown_after_upgrade_and_hint_probe_uses_index(claim_rules):
    url, store = claim_rules
    root, = await _mention(url, pending=None)
    await store.reserve_codex([root])
    await get_engine(url).dispose()
    path = url.split("///", 1)[1]
    with closing(sqlite3.connect(path)) as database:
        database.execute("DROP INDEX ix_channel_wake_deliveries_codex_hint_pending")
        database.execute("ALTER TABLE channel_wake_deliveries DROP COLUMN codex_hint_pending")
        database.commit()

    await init_db(url)
    await init_db(url)
    [saved], _ = await WakePushStore(url).rows(message_id=root.message_id, limit=1)
    assert saved.codex_hint_pending is None
    assert saved.stage == "attempted" and saved.codex_wake_id == root.codex_wake_id

    plans = []
    sync_engine = get_engine(url).sync_engine

    def explain_query(_connection, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().startswith("SELECT"):
            with closing(sqlite3.connect(path)) as database:
                plan = database.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                plans.extend(row[3] for row in plan)

    event.listen(sync_engine, "before_cursor_execute", explain_query)
    try:
        assert await store.claim_codex_hint(PROJECT, THREAD, now=root.decided_at, window_id=WINDOW) is None
    finally:
        event.remove(sync_engine, "before_cursor_execute", explain_query)
    assert any("SEARCH channel_wake_deliveries USING INDEX ix_channel_wake_deliveries_codex_hint_pending" in step
               for step in plans), plans
    assert not any("SCAN channel_wake_deliveries" in step for step in plans), plans
