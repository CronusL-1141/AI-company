"""Codex pointer reservation and receipts through independent SQLite transactions."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event

from aiteam.storage.connection import begin_write, get_engine, get_session, init_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

NOW = datetime(2026, 12, 12, 3, tzinfo=UTC)
SOURCES = frozenset({"channel", "other-local"})


@pytest.fixture
async def ledger(tmp_path, migrated_db):
    url = migrated_db(tmp_path / 'wake.sqlite')
    await init_db(url)
    yield url, WakePushStore(url)
    await get_engine(url).dispose()


def _attempt(message, *, channel="team:dev", project="project", source="channel", at=NOW,
             sender="sender", thread="thread", aliases=("target",)):
    wake_id = str(uuid4())
    return [
        WakeDelivery(
            message_id=message, message_source=source, project_id=project, channel=channel, mention=mention,
            target_harness=HarnessId.CODEX, target_session_id=thread, sender_session_id=sender,
            stage=WakeStage.ATTEMPTED, reserved_at=at, decided_at=at, codex_wake_id=wake_id,
        )
        for mention in aliases
    ]


async def test_concurrent_requests_reserve_one_pointer_across_channels(ledger):
    # Given 48 concurrent requests targeting one thread in the same project.
    url, store = ledger
    requests = [
        _attempt(f"message-{index}", channel=f"team:dev-{index % 3}", aliases=("target", "alias"))
        for index in range(48)
    ]

    # When two contenders try to write while a separate transaction holds the lock.
    # Without the guard, both read the empty ledger before they can insert.
    engine = get_engine(url).sync_engine
    waiting = 0
    contenders_ready = asyncio.Event()

    def observe_writes(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal waiting
        if statement.startswith(("BEGIN IMMEDIATE", "INSERT INTO channel_wake_deliveries")):
            waiting += 1
            if waiting == 2:
                contenders_ready.set()

    async with asyncio.TaskGroup() as tasks:
        async with get_session(url) as blocker:
            await begin_write(blocker)
            event.listen(engine, "before_cursor_execute", observe_writes)
            try:
                claims = [tasks.create_task(store.reserve_codex(rows)) for rows in requests]
                await asyncio.wait_for(contenders_ready.wait(), timeout=10)
            finally:
                event.remove(engine, "before_cursor_execute", observe_writes)
    reservations = [task.result() for task in claims]

    # Then exactly one request can dispatch and all ledger rows have its wake id.
    [root] = [rows[0] for rows, (ids, merged) in zip(requests, reservations, strict=True) if ids and merged is None]
    assert all(len(ids) == 2 and merged in (None, root.message_id) for ids, merged in reservations)
    rows, total = await WakePushStore(url).rows(project_id="project", limit=100)
    assert total == 96
    assert {row.codex_wake_id for row in rows} == {root.codex_wake_id}
    assert {(row.codex_route, row.stage, row.body_sent) for row in rows} == {("pending", "attempted", False)}
    assert all(row.merged_into == (None if row.message_id == root.message_id else root.message_id) for row in rows)


async def _confirm(url, store, wake_id, at, *, thread="thread", project_id="project"):
    async with get_session(url) as session:
        return await store.confirm_codex_prompt(session, thread, wake_id, at, SOURCES, project_id=project_id)


@pytest.mark.parametrize("hook_before_finish", [False, True], ids=["finished-first", "hook-first"])
async def test_transport_and_root_hook_settle_the_whole_pointer_group(ledger, hook_before_finish):
    url, store = ledger
    root, = _attempt("root")
    member, = _attempt("member", channel="team:review", at=NOW + timedelta(seconds=2))
    ids, merged = await store.reserve_codex([root])
    assert (ids, merged) == ([root.id], None)
    assert await store.reserve_codex([member]) == ([member.id], "root")

    # The hook's origin time can predate a member inserted while the request was in flight.
    turn = NOW + timedelta(seconds=1)

    async def finish():
        await store.finish_many(ids, WakeStage.WRITTEN, at=NOW, queue_item_id="item",
                                body_sent=True, codex_route="queue")

    assert await _confirm(url, store, member.codex_wake_id, turn + timedelta(seconds=1)) == (set(), None)
    wrong_thread = await _confirm(url, store, root.codex_wake_id, turn + timedelta(seconds=1), thread="wrong-thread")
    assert wrong_thread == (set(), None)
    assert await _confirm(url, store, root.codex_wake_id, NOW - timedelta(seconds=1)) == (set(), None)
    receipt = (set(), ("project", root.channel, 0))
    if hook_before_finish:
        assert await _confirm(url, store, root.codex_wake_id, turn) == receipt
        await finish()
    else:
        await finish()
        rows, _ = await WakePushStore(url).rows(limit=2)
        assert {(row.stage, row.codex_route, row.queue_item_id, row.body_sent) for row in rows} == {
            ("written", "queue", "item", False),
        }
        assert await _confirm(url, store, root.codex_wake_id, turn) == receipt

    rows, _ = await WakePushStore(url).rows(limit=2)
    assert {(row.stage, row.codex_route, row.queue_item_id, row.turn_at, row.body_sent) for row in rows} == {
        ("delivered", "queue", "item", turn, False),
    }
    assert not any(row.channel_acknowledged or row.read_at for row in rows)
    assert await _confirm(url, store, root.codex_wake_id, turn + timedelta(seconds=1)) == (set(), None)
    later, = _attempt("later", at=NOW + timedelta(seconds=3))
    assert await store.reserve_codex([later]) == ([later.id], None)


async def test_failed_pointer_stops_merging_and_keeps_its_route(ledger):
    url, store = ledger
    root, = _attempt("root")
    member, = _attempt("member")
    await store.reserve_codex([root])
    await store.reserve_codex([member])
    await store.finish_many([root.id], WakeStage.FAILED, reason="timeout", at=NOW)

    rows, _ = await WakePushStore(url).rows(limit=2)
    assert {(row.stage, row.reason, row.codex_route, row.body_sent) for row in rows} == {
        ("failed", "timeout", "pending", False),
    }
    later, = _attempt("later")
    assert await store.reserve_codex([later]) == ([later.id], None)


async def test_backlog_and_health_count_physical_writes_per_group(ledger):
    url, store = ledger
    root = _attempt("root", sender="first", aliases=("target", "alias"))
    second = _attempt("second", sender="another", aliases=("target", "alias"))
    third = _attempt("third", sender="another")
    root_ids, _ = await store.reserve_codex(root)
    await store.reserve_codex(second)
    await store.finish_many(root_ids, WakeStage.WRITTEN, at=NOW, target_idle=True,
                            codex_route="queue", queue_item_id="item")
    assert await store.reserve_codex(third) == ([third[0].id], "root")

    # A merged pointer is one physical write, with an individual lookup for each sender's message.
    reloaded = WakePushStore(url)
    global_items, global_total = await reloaded.codex_wakes("project", SOURCES, limit=1)
    sender_items, sender_total = await reloaded.codex_wakes("project", SOURCES, limit=1, sender_session_id="another")
    history, history_total = await reloaded.codex_wakes("project", SOURCES, limit=1, message_id="third")
    assert global_total == sender_total == history_total == 1
    assert global_items[0].message_id == "root"
    assert sender_items[0].sender_session_id == "another" and sender_items[0].merged_into == "root"
    assert history[0].message_id == "third" and history[0].queue_item_id == "item"
    assert await reloaded.codex_wakes("project", SOURCES, limit=1, offset=1) == ([], 1)
    assert await reloaded.codex_wakes("project", SOURCES, limit=1, sender_session_id="unknown") == ([], 0)

    effect, misses, oldest, uncertain = await reloaded.since_last_effect(
        HarnessId.CODEX, legacy_before=NOW - timedelta(minutes=20), idle_before=NOW + timedelta(minutes=9),
        codex_before=NOW, delivery_sources=SOURCES, threshold=1,
    )
    assert effect is False and misses == 1 and oldest.message_id == "root" and uncertain is None


@pytest.mark.parametrize(("stage", "reason", "route"), [
    pytest.param(None, "", "pending", id="abandoned-reservation"),
    pytest.param(WakeStage.ATTEMPTED, "codex_write_uncertain", "pending", id="uncertain-write"),
    pytest.param(WakeStage.WRITTEN, "", "queue_only", id="queue-only"),
    pytest.param(WakeStage.WRITTEN, "codex_queue_start_uncertain", "queue_only", id="uncertain-start"),
    pytest.param(WakeStage.WRITTEN, "", "steer", id="steer"),
])
async def test_group_expires_from_the_first_transport_outcome_or_unfinished_reservation(ledger, stage, reason, route):
    url, store = ledger
    root, = _attempt("root")
    await store.reserve_codex([root])
    if stage is None:
        deadline = NOW + timedelta(minutes=30)
    else:
        submitted = NOW + timedelta(minutes=4)
        await store.finish_many([root.id], stage, at=submitted, reason=reason, codex_route=route)
        deadline = submitted + timedelta(minutes=10)
    deadline = deadline.astimezone(timezone(timedelta(hours=-8)))
    await get_engine(url).dispose()

    # A plain read and unrelated turn do not confirm the input or reset its deadline.
    store = WakePushStore(url)
    before = deadline - timedelta(seconds=1)
    await store.record_read("project", "team:dev", "thread", HarnessId.CODEX, before, now=before,
                            delivery_sources=SOURCES)
    assert await store.record_turn("thread", before, observed_within_s=60, delivery_sources=SOURCES) == set()
    recent, = _attempt("recent", at=before)
    assert await store.reserve_codex([recent]) == ([recent.id], root.message_id)

    # Even a just-merged message cannot extend the old group's lifetime.
    later, = _attempt("later", at=deadline)
    assert await store.reserve_codex([later]) == ([later.id], None)
    [original], _ = await store.rows(message_id=root.message_id, limit=1)
    assert original.turn_at is None

    # A real late acknowledgement still confirms that old group and only that group.
    assert await _confirm(url, store, root.codex_wake_id, deadline) == (set(), ("project", root.channel, 0))
    confirmed, _ = await store.rows(limit=3)
    turns = {row.message_id: row.turn_at for row in confirmed}
    assert turns == {root.message_id: deadline, recent.message_id: deadline, later.message_id: None}


async def test_a_late_transport_result_cannot_revive_an_abandoned_root(ledger):
    url, store = ledger
    original, = _attempt("original")
    assert await store.reserve_codex([original]) == ([original.id], None)
    expires = NOW + timedelta(minutes=30)
    replacement, = _attempt("replacement", at=expires)
    assert await store.reserve_codex([replacement]) == ([replacement.id], None)

    # A delayed write result for the old reservation comes in after the new group exists.
    finished = expires + timedelta(seconds=1)
    await store.finish_many([original.id], WakeStage.WRITTEN, at=finished, codex_route="queue_only")
    another, = _attempt("another", at=finished)
    assert await store.reserve_codex([another]) == ([another.id], replacement.message_id)

    # The old queue cannot reappear even when the replacement's hook finishes its group.
    assert await _confirm(url, store, replacement.codex_wake_id, finished) == (
        set(), ("project", replacement.channel, 0),
    )
    following, = _attempt("following", at=finished)
    assert await store.reserve_codex([following]) == ([following.id], None)


async def test_root_follows_reservation_order_when_decisions_arrive_out_of_order(ledger):
    url, store = ledger
    fast, = _attempt("fast", at=NOW + timedelta(seconds=1))
    slow, = _attempt("slow")
    assert await store.reserve_codex([fast]) == ([fast.id], None)
    after = NOW + timedelta(seconds=2)
    assert await _confirm(url, store, fast.codex_wake_id, after) == (set(), ("project", fast.channel, 0))

    # This send started routing earlier, but reached the ledger after the other group closed.
    assert await store.reserve_codex([slow]) == ([slow.id], None)
    following, = _attempt("following", at=after)
    assert await store.reserve_codex([following]) == ([following.id], slow.message_id)


async def test_root_key_is_project_source_and_thread_and_ignores_legacy_writes(ledger):
    _, store = ledger
    legacy, = _attempt("legacy")
    assert await store.record(legacy)
    await store.finish_many([legacy.id], WakeStage.WRITTEN, at=NOW, body_sent=True)

    root, = _attempt("root")
    assert await store.reserve_codex([root]) == ([root.id], None)
    assert await store.reserve_codex([root]) == ([], "root")
    for independent in (
        _attempt("other-project", project="other"),
        _attempt("other-source", source="other-local"),
        _attempt("other-thread", thread="other"),
    ):
        assert await store.reserve_codex(independent) == ([independent[0].id], None)


@pytest.mark.parametrize("project_id", ["project", ""], ids=["explicit-project", "historical-hook"])
async def test_matched_pointer_blocks_the_delivered_prefix_of_a_later_body(ledger, project_id):
    url, store = ledger
    repo = StorageRepository(db_url=url)
    pointer_message = await repo.create_channel_message(
        "team:dev", "sender", "pointer text", ["target"], project_id="project",
    )
    pointer, = _attempt(pointer_message.id, at=pointer_message.created_at)
    await store.reserve_codex([pointer])
    await store.finish_many([pointer.id], WakeStage.WRITTEN, at=pointer_message.created_at, codex_route="queue")
    prompt_time = pointer_message.created_at + timedelta(seconds=1)
    assert await _confirm(url, store, pointer.codex_wake_id, prompt_time, project_id=project_id) == (
        set(), ("project", "team:dev", 1),
    )

    direct_message = await repo.create_channel_message(
        "team:dev", "sender", "direct text", ["target"], project_id="project",
    )
    direct, = _attempt(direct_message.id, at=direct_message.created_at)
    assert await store.record(direct)
    direct_turn = direct_message.created_at + timedelta(seconds=1)
    assert await _confirm(url, store, direct.codex_wake_id, direct_turn, project_id=project_id) == (
        {("project", "team:dev", "target")}, None,
    )
    assert await repo.delivered_channel_prefix("target", "team:dev", "project", SOURCES) is None
    assert await repo.get_channel_cursor("target", "team:dev", "project") is None

    await repo.set_channel_cursor("target", "team:dev", "project", pointer_message.created_at)
    assert await repo.delivered_channel_prefix("target", "team:dev", "project", SOURCES) == direct_message.created_at
