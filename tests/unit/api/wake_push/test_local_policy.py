"""Wake delivery policy through the channel route and the caller's LAN handoff."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from aiteam.api.routes import channels
from aiteam.api.wake_push import entry, observer, template
from aiteam.api.wake_push.entry import SOURCE_CHECKS, WakeOrigin, wake_on_message
from aiteam.api.wake_push.transport import TransportResult
from aiteam.clock import utc_now
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeReason, WakeSender, WakeSource, WakeStage

from ..identity.world import cc_session, codex_thread

CC, CODEX = HarnessId.CLAUDE_CODE, HarnessId.CODEX
CHANNEL = "team:wake"
ORIGIN = WakeOrigin(source=WakeSource.CHANNEL, sender=WakeSender.CODEX)
LAN = WakeOrigin(source=WakeSource.LAN, sender=WakeSender.LAN)


async def _stored(wake, names, *, channel=CHANNEL, content="message body"):
    return await wake.repo.create_channel_message(channel=channel, sender="peer", content=content,
                                                   mentions=names, project_id=wake.project_id)


async def _handoff(wake, message, origin):
    wake_on_message(wake.repo, message, origin)
    await wake.settled()


async def test_local_checks_whether_this_message_is_unread(wake, transports):
    name = await wake.cc_session(cc_session("3ca3"))
    older = await _stored(wake, [name])
    response = await wake.client.post(f"/api/channels/{CHANNEL}/read-cursor", json={
        "reader": name, "project_id": wake.project_id, "last_read_at": older.created_at.isoformat(),
    })
    assert response.status_code == 200
    latest = await _stored(wake, [name])

    await _handoff(wake, older, ORIGIN)
    await _handoff(wake, latest, ORIGIN)

    assert [(row["message_id"], row["stage"], row["reason"]) for row in wake.rows()] == [
        (older.id, "skipped", "already_read"), (latest.id, "written", ""),
    ]
    assert len(transports[CC].delivered) == 1


async def test_a_prompt_during_transport_completion_does_not_repeat_the_mention(wake, transports, monkeypatch):
    cc = cc_session("3ca3")
    name = await wake.cc_session(cc)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    finishing, release, checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finish = WakePushStore.finish_many
    pending = WakePushStore.unturned_write

    async def paused_finish(store, *args, **kwargs):
        finishing.set()
        await release.wait()
        await finish(store, *args, **kwargs)

    async def read_pending(store, session_id):
        result = await pending(store, session_id)
        checked.set()
        return result

    monkeypatch.setattr(WakePushStore, "finish_many", paused_finish)
    monkeypatch.setattr(WakePushStore, "unturned_write", read_pending)

    # Release once the observer reaches the held completion lock, or once an
    # unguarded observer has actually read the older ledger state.
    lock_for = getattr(observer, "settlement_lock", None)
    if lock_for is not None:
        @asynccontextmanager
        async def watched_lock(session_id):
            lock = lock_for(session_id)
            if lock.locked():
                checked.set()
            async with lock:
                yield

        monkeypatch.setattr(observer, "settlement_lock", watched_lock)

    message = await _stored(wake, [name], content="a just-delivered message")
    wake_on_message(wake.repo, message, ORIGIN)
    async with asyncio.TaskGroup() as callers:
        try:
            await asyncio.wait_for(finishing.wait(), timeout=10)
            assert len(transports[CC].delivered) == 1
            assert wake.outcome(name)[0] == "attempted"
            prompt = callers.create_task(wake.prompt(cc))
            await asyncio.wait_for(checked.wait(), timeout=10)
        finally:
            release.set()

    told = prompt.result()
    await wake.settled()
    assert f'reader="{name}"' not in told["model_text"], told
    assert wake.outcome(name)[0] == "delivered"
    cursor = await wake.repo.get_channel_cursor(name, CHANNEL, wake.project_id)
    assert cursor is not None and cursor.last_read_at == message.created_at


async def test_rename_after_send_keeps_the_named_watermark_and_displays_the_current_name(wake, transports, monkeypatch):
    cc = cc_session("3ca3")
    old_name = await wake.cc_session(cc)
    handoffs = []

    def hold_handoff(*args):
        handoffs.append(args)

    monkeypatch.setattr(channels, "wake_on_message", hold_handoff)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    message_id = await wake.send_as("codex", codex_thread("aaaa"), [f"@{old_name}"])
    await wake.declare(cc, name="cc-reviewer")
    (handoff,) = handoffs
    wake_on_message(*handoff)
    await wake.settled()

    ((target, push),) = transports[CC].delivered
    assert target.session_id == cc and push.mention == "cc-reviewer"
    (row,) = wake.rows()
    assert (row["mention"], row["message_id"]) == (f"@{old_name}", message_id)
    await wake.prompt(cc)
    assert wake.outcome(f"@{old_name}")[:2] == ("delivered", "")
    cursor = await wake.repo.get_channel_cursor(old_name, CHANNEL, wake.project_id)
    assert cursor is not None and cursor.last_read_at == handoff[1].created_at
    assert await wake.repo.get_channel_cursor("cc-reviewer", CHANNEL, wake.project_id) is None


@pytest.mark.parametrize("result", [
    TransportResult(WakeStage.WRITTEN),
    TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT, detail="no answer in 15 s"),
], ids=["written", "failed"])
async def test_distinct_stored_mentions_to_one_target_share_the_transport(wake, transports, result):
    cc = cc_session("3ca3")
    old_name = await wake.cc_session(cc)
    await wake.declare(cc, name="cc-reviewer")
    preflights = []

    async def checked():
        preflights.append(cc)

    transports[CC].before_deliver = checked
    transports[CC].result = result

    # Historical data can mention both the default name and a declared name.
    message = await _stored(wake, [f"@{old_name}", "cc-reviewer", old_name], content="first line\nsecond line")
    await _handoff(wake, message, ORIGIN)

    rows = wake.rows()
    assert [(row["mention"], row["message_id"], row["target_session_id"]) for row in rows] == [
        (f"@{old_name}", message.id, cc), ("cc-reviewer", message.id, cc),
    ]
    assert {(row["stage"], row["reason"], row["detail"]) for row in rows} == {
        (result.stage, result.reason, result.detail),
    }
    assert {row["body_sent"] for row in rows} == {1 if result.stage == WakeStage.WRITTEN else None}
    assert rows[0]["transport_at"] == rows[1]["transport_at"] is not None
    assert preflights == [cc]
    ((_, push),) = transports[CC].delivered
    assert (push.mention, push.sender, push.content) == ("cc-reviewer", "peer", "first line\nsecond line")


async def test_local_send_does_not_run_a_registered_source_check(wake, transports, monkeypatch):
    name = await wake.cc_session(cc_session("3ca3"))
    calls = []

    async def revoked(target, push):
        calls.append(target.session_id)
        return WakeReason.TRANSPORT_ERROR

    monkeypatch.setitem(SOURCE_CHECKS, WakeSource.CHANNEL, revoked)
    await wake.send_as("codex", codex_thread("aaaa"), [name], observe=False)

    assert calls == []
    assert wake.outcome(name)[:2] == ("written", "")
    assert len(transports[CC].delivered) == 1


async def test_lan_rechecks_source_before_writing_the_pointer(wake, transports, monkeypatch):
    cc = cc_session("3ca3")
    name = await wake.cc_session(cc)
    checked = []

    async def confirm(target, push):
        checked.append(target.session_id)
        return None if len(checked) == 1 else "peer_revoked"

    async def english(target):
        return "en"

    monkeypatch.setitem(SOURCE_CHECKS, WakeSource.LAN, confirm)
    monkeypatch.setattr(template, "language_for", english)
    await _handoff(wake, await _stored(wake, [name]), LAN)
    ((target, push),) = transports[CC].delivered
    assert await template.text_for(target, push) == (
        '[From AI Team OS-LAN] 1 unread message(s) for you on channel "team:wake". '
        'Read them with channel_read(channel="team:wake").'
    )
    assert not any((push.mention, push.sender, push.content))
    assert wake.rows()[0]["body_sent"] is None
    await wake.prompt(cc)
    assert wake.outcome(name)[:2] == ("observed_turn", "")
    assert await wake.repo.get_channel_cursor(name, CHANNEL, wake.project_id) is None

    # Read clears the legacy merge rule so the second message reaches the recheck.
    await wake.read_as("cc", cc)
    assert wake.outcome(name)[:2] == ("read_confirmed", "")
    await _handoff(wake, await _stored(wake, [name]), LAN)
    assert checked == [cc, cc]
    assert wake.outcome(name)[:2] == ("skipped", "peer_revoked")
    assert len(transports[CC].delivered) == 1


async def test_a_legacy_wait_binding_does_not_block_the_lan_pointer(wake, transports):
    cc = cc_session("3ca3")
    name = await wake.cc_session(cc)
    wake.seed_legacy_wait(cc, CC)

    await _handoff(wake, await _stored(wake, [name]), LAN)

    assert wake.outcome(name)[:2] == ("written", "")
    assert wake.delivered_to(CC) == [cc]


async def test_a_legacy_wait_binding_alone_does_not_trigger_turn_recording(wake, monkeypatch):
    cc = cc_session("3ca3")
    await wake.cc_session(cc)
    wake.seed_legacy_wait(cc, CC)
    saved = wake.bindings()
    transactions = []
    unit_of_work = observer.unit_of_work

    def observed_transaction(*args, **kwargs):
        transactions.append(1)
        return unit_of_work(*args, **kwargs)

    monkeypatch.setattr(observer, "unit_of_work", observed_transaction)

    await wake.prompt(cc)

    assert transactions == []
    assert wake.bindings() == saved


async def test_lan_keeps_the_unread_merge_and_thread_pending_rules(wake, transports, monkeypatch):
    cc_name = await wake.cc_session(cc_session("3ca3"))
    codex_name = await wake.codex_session(codex_thread("aaaa"))

    await _handoff(wake, await _stored(wake, [cc_name, codex_name]), LAN)
    await _handoff(wake, await _stored(wake, [cc_name, codex_name]), LAN)

    assert wake.outcome(cc_name)[:2] == ("skipped", "awaiting_read")
    assert wake.outcome(codex_name)[:2] == ("skipped", "thread_pending")
    assert len(transports[CC].delivered) == len(transports[CODEX].delivered) == 1

    after_merge_window = utc_now() + timedelta(minutes=31)
    monkeypatch.setattr(entry, "utc_now", lambda: after_merge_window)
    await _handoff(wake, await _stored(wake, [cc_name]), LAN)
    assert wake.outcome(cc_name)[:2] == ("written", "")
    assert len(transports[CC].delivered) == 2


async def test_lan_keeps_the_fanout_cap(wake, transports):
    names = [await wake.cc_session(cc_session(f"f{index}0{index}")) for index in range(5)]

    await _handoff(wake, await _stored(wake, names), LAN)

    assert [row["reason"] for row in wake.rows()] == ["", "", "", "", "fanout_cap"]
    assert len(transports[CC].delivered) == 4
