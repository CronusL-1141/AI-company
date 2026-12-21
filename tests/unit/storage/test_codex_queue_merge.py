"""Codex queue decisions and prompt confirmations across SQLite transactions."""

import asyncio
import json
import os
import sys
from contextvars import Context
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event

from aiteam.storage.connection import begin_write, get_engine, get_session, init_db, unit_of_work
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

PROJECT = "project"
THREAD = "thread"
WINDOW = "window"
SOURCES = frozenset({"channel", "peer"})


@pytest.fixture
async def ledger(tmp_path, migrated_db):
    url = migrated_db(tmp_path / 'wake.sqlite')
    await init_db(url)
    yield url, WakePushStore(url)
    await get_engine(url).dispose()


async def _mention(url, *, channel="team:dev", project=PROJECT, mentions=("target",), **fields):
    message = await StorageRepository(db_url=url).create_channel_message(
        channel, "sender", "channel text", list(mentions), project_id=project,
    )
    defaults = {
        "message_id": message.id, "message_source": "channel", "project_id": project, "channel": channel,
        "target_harness": HarnessId.CODEX, "target_session_id": THREAD, "target_window_id": WINDOW,
        "stage": WakeStage.ATTEMPTED, "reserved_at": message.created_at, "decided_at": message.created_at,
        "codex_wake_id": str(uuid4()),
    }
    return [WakeDelivery(mention=name, **(defaults | fields)) for name in mentions]


async def _queue(store, root, *, item_id=None, route="queue"):
    ids, merged = await store.reserve_codex([root])
    assert (ids, merged) == ([root.id], None)
    item_id = str(uuid4()) if item_id is None else item_id
    await store.finish_many(ids, WakeStage.WRITTEN, at=root.decided_at, queue_item_id=item_id, codex_route=route)
    return item_id


@pytest.mark.parametrize("route", ["queue", "queue_only", "resume"])
async def test_new_mention_joins_a_still_queued_reminder_after_ack_and_timeout(ledger, route):
    # Given: the original body was ACKed, but the native queue still contains its reminder.
    url, store = ledger
    [root] = await _mention(url)
    item_id = await _queue(store, root, route=route)
    repo = StorageRepository(db_url=url)
    await repo.set_channel_cursor(root.mention, root.channel, PROJECT, root.decided_at)
    [later] = await _mention(url, channel="team:review", decided_at=root.decided_at + timedelta(minutes=45))
    checks = []

    async def queued(queue_item_id, wake_id):
        checks.append((queue_item_id, wake_id))
        return True

    # When: a new mention reaches the reservation entry point after both old release conditions.
    await get_engine(url).dispose()
    assert await WakePushStore(url).reserve_codex([later], queue_check=queued) == ([later.id], root.message_id)
    assert checks == [(item_id, root.codex_wake_id)]

    # Then: the same durable reminder carries the new mention, with only its body unread.
    reloaded = WakePushStore(url)
    [original], _ = await reloaded.rows(message_id=root.message_id, limit=1)
    [addition], _ = await reloaded.rows(message_id=later.message_id, limit=1)
    assert original.channel_acknowledged and not addition.channel_acknowledged
    assert (addition.codex_wake_id, addition.queue_item_id, addition.stage, addition.body_sent) == (
        root.codex_wake_id, item_id, WakeStage.WRITTEN, False,
    )
    assert await repo.get_channel_cursor(later.mention, later.channel, PROJECT) is None


@pytest.mark.parametrize("evidence", [False, None], ids=["absent", "uncertain"])
async def test_without_queue_proof_the_old_grace_and_expiry_still_apply(ledger, evidence):
    url, store = ledger
    [root] = await _mention(url)
    item_id = await _queue(store, root)
    [inside] = await _mention(url, decided_at=root.decided_at + timedelta(minutes=9))
    [outside] = await _mention(url, decided_at=root.decided_at + timedelta(minutes=10))
    checks = []

    async def queued(queue_item_id, wake_id):
        checks.append((queue_item_id, wake_id))
        return evidence

    # The grace period protects even an item in the process of native intake.
    assert await store.reserve_codex([inside], queue_check=queued) == ([inside.id], root.message_id)
    assert checks == []
    assert await store.reserve_codex([outside], queue_check=queued) == ([outside.id], None)
    assert checks == [(item_id, root.codex_wake_id)]
    [saved], _ = await WakePushStore(url).rows(message_id=outside.message_id, limit=1)
    assert (saved.codex_wake_id, saved.queue_item_id, saved.stage) == (outside.codex_wake_id, None, WakeStage.ATTEMPTED)


@pytest.mark.parametrize(("field", "value"), [
    ("project_id", "other"), ("message_source", "peer"),
    ("target_session_id", "another-thread"), ("target_window_id", "another-window"),
])
async def test_queue_probe_stays_in_its_ledger_scope_and_window(ledger, field, value):
    url, store = ledger
    [root] = await _mention(url)
    await _queue(store, root)
    [later] = await _mention(url, decided_at=root.decided_at + timedelta(minutes=45))
    later = later.model_copy(update={field: value})

    async def queued(_item_id, _wake_id):
        pytest.fail("another scope's reminder is not a queue probe candidate")

    assert await store.reserve_codex([later], queue_check=queued) == ([later.id], None)


@pytest.mark.parametrize("defect", ["route", "item-id", "wake-id", "failed"])
async def test_only_durable_queue_items_with_both_ids_can_extend_the_grace(ledger, defect):
    url, store = ledger
    [root] = await _mention(url)
    if defect == "wake-id":
        root = root.model_copy(update={"codex_wake_id": "invalid"})
    await _queue(store, root, item_id="invalid" if defect == "item-id" else None,
                 route="steer" if defect == "route" else "queue")
    if defect == "failed":
        await store.finish_many([root.id], WakeStage.FAILED, at=root.decided_at, reason="timeout",
                                queue_item_id=str(uuid4()))
    [later] = await _mention(url, decided_at=root.decided_at + timedelta(minutes=45))

    async def queued(_item_id, _wake_id):
        pytest.fail("the matching durable native enqueue is missing")

    assert await store.reserve_codex([later], queue_check=queued) == ([later.id], None)


@pytest.mark.parametrize("action", ["confirm", "replace", "change-item"])
async def test_queue_lookup_cannot_resurrect_a_changed_root(ledger, action):
    url, store = ledger
    [root] = await _mention(url)
    item_id = await _queue(store, root)
    later_at = root.decided_at + timedelta(minutes=45)
    [later] = await _mention(url, decided_at=later_at)
    [replacement] = await _mention(url, decided_at=later_at)
    checks = []

    async def queued(queue_item_id, wake_id):
        checks.append((queue_item_id, wake_id))
        # These writes must finish before the observation returns.
        other = WakePushStore(url)
        if action == "replace":
            await other.reserve_codex([replacement])
            await other.finish_many([replacement.id], WakeStage.FAILED, at=later_at)
        elif action == "confirm":
            async with get_session(url) as session:
                await other.confirm_codex_prompt(
                    session, THREAD, root.codex_wake_id, later_at, SOURCES, project_id=PROJECT,
                )
        else:
            await other.finish_many([root.id], WakeStage.WRITTEN, at=root.decided_at, queue_item_id=str(uuid4()))
        return True

    async with asyncio.timeout(5):
        assert await store.reserve_codex([later], queue_check=queued) == ([later.id], None)
    assert checks == [(item_id, root.codex_wake_id)]
    [saved], _ = await WakePushStore(url).rows(message_id=later.message_id, limit=1)
    assert (saved.merged_into, saved.codex_wake_id, saved.turn_at) == (None, later.codex_wake_id, None)


async def test_concurrent_mentions_keep_one_overdue_reminder(ledger):
    url, store = ledger
    [root] = await _mention(url)
    item_id = await _queue(store, root)
    requests = [await _mention(url, channel=f"team:topic-{i % 3}",
                               decided_at=root.decided_at + timedelta(minutes=45)) for i in range(48)]

    async def queued(queue_item_id, wake_id):
        assert (queue_item_id, wake_id) == (item_id, root.codex_wake_id)
        return True

    results = await asyncio.gather(*(store.reserve_codex(rows, queue_check=queued) for rows in requests))
    assert results == [([rows[0].id], root.message_id) for rows in requests]
    saved, total = await WakePushStore(url).rows(limit=50)
    assert total == 49
    assert {(row.message_id, row.merged_into) for row in saved if row.merged_into is None} == {(root.message_id, None)}
    assert {(row.codex_wake_id, row.queue_item_id) for row in saved} == {(root.codex_wake_id, item_id)}


async def test_ack_committed_after_preview_can_still_find_the_queued_reminder(ledger):
    url, store = ledger
    [root] = await _mention(url)
    item_id = await _queue(store, root)
    [later] = await _mention(url, channel="team:review")
    checks = []
    trying_to_reserve = asyncio.Event()
    engine = get_engine(url).sync_engine

    def observe_write_lock(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("BEGIN IMMEDIATE"):
            trying_to_reserve.set()

    async def queued(queue_item_id, wake_id):
        checks.append((queue_item_id, wake_id))
        return True

    # The reservation's preview sees the old unacknowledged snapshot. Commit the
    # ACK only when the reservation starts acquiring a write lock of its own.
    async with asyncio.TaskGroup() as tasks:
        async with unit_of_work(begin_write, url):
            await StorageRepository(db_url=url).set_channel_cursor(root.mention, root.channel, PROJECT, root.decided_at)
            event.listen(engine, "before_cursor_execute", observe_write_lock)
            try:
                reservation = tasks.create_task(store.reserve_codex([later], queue_check=queued), context=Context())
                await asyncio.wait_for(trying_to_reserve.wait(), timeout=5)
            finally:
                event.remove(engine, "before_cursor_execute", observe_write_lock)
    assert reservation.result() == ([later.id], root.message_id)
    assert checks == [(item_id, root.codex_wake_id)]


async def test_matching_prompt_receives_the_distinct_unread_total_once(ledger):
    # Given: a queued reminder for a read message, and two unread additions with aliases.
    url, store = ledger
    [root] = await _mention(url)
    await _queue(store, root)
    first = await _mention(url, channel="team:review", mentions=("target", "alias"))
    second = await _mention(url, channel="team:triage", mentions=("target", "alias"))
    for rows in (first, second):
        assert await store.reserve_codex(rows) == ([row.id for row in rows], root.message_id)
    repo = StorageRepository(db_url=url)
    await repo.set_channel_cursor(root.mention, root.channel, PROJECT, root.decided_at)
    await get_engine(url).dispose()
    at = second[0].decided_at + timedelta(seconds=1)

    # When: a fresh process confirms a historical session's prompt without project scope.
    source = Path(__file__).resolve().parents[3] / "src"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", """
import asyncio
import json
import sys
from datetime import datetime

from aiteam.storage.connection import get_engine, get_session
from aiteam.storage.wake_push import WakePushStore
from aiteam.storage import wake_push

async def confirm():
    url, thread, wake_id, at, *sources = sys.argv[1:]
    async with get_session(url) as session:
        bodies, receipt = await WakePushStore(url).confirm_codex_prompt(
            session, thread, wake_id, datetime.fromisoformat(at), frozenset(sources), project_id='',
        )
    await get_engine(url).dispose()
    print(json.dumps([wake_push.__file__, list(bodies), receipt]))

asyncio.run(confirm())
""", url, THREAD, root.codex_wake_id, at.isoformat(), *sorted(SOURCES),
        env=os.environ | {"PYTHONPATH": str(source)}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output, error = await child.communicate()
    assert child.returncode == 0, error.decode()
    loaded, bodies, receipt = json.loads(output)
    assert Path(loaded).resolve() == source / "aiteam" / "storage" / "wake_push.py"
    assert (bodies, receipt) == ([], [PROJECT, root.channel, 2])

    # Then: all members have the same turn and replays return neither a count nor cursor evidence.
    reloaded = WakePushStore(url)
    async with get_session(url) as session:
        replay = await reloaded.confirm_codex_prompt(session, THREAD, root.codex_wake_id, at, SOURCES, project_id="")
        assert replay == (set(), None)
    saved, total = await reloaded.rows(limit=5)
    assert total == 5
    assert {row.turn_at for row in saved} == {at}
    assert {row.stage for row in saved} == {WakeStage.DELIVERED}
    assert {row.message_id for row in saved if row.channel_acknowledged} == {root.message_id}


async def test_prompt_receipt_requires_a_unique_or_explicit_project_match(ledger):
    url, store = ledger
    [root] = await _mention(url)
    [other] = await _mention(url, project="another-project", codex_wake_id=root.codex_wake_id)
    await _queue(store, root)
    await _queue(store, other)
    at = other.decided_at + timedelta(seconds=1)

    for project in ("", "wrong-project"):
        async with get_session(url) as session:
            assert await store.confirm_codex_prompt(session, THREAD, root.codex_wake_id, at, SOURCES,
                                                    project_id=project) == (set(), None)
    async with get_session(url) as session:
        result = await store.confirm_codex_prompt(session, THREAD, root.codex_wake_id, at, SOURCES,
                                                  project_id=other.project_id)
        assert result == (set(), (other.project_id, other.channel, 1))
    reloaded = WakePushStore(url)
    [unconfirmed], _ = await reloaded.rows(message_id=root.message_id, limit=1)
    [confirmed], _ = await reloaded.rows(message_id=other.message_id, limit=1)
    assert (unconfirmed.stage, unconfirmed.turn_at) == (WakeStage.WRITTEN, None)
    assert (confirmed.stage, confirmed.turn_at) == (WakeStage.DELIVERED, at)
