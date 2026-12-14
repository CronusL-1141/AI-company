"""A lost Codex prompt confirmation cannot suppress later channel mentions."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from aiteam.api.routes import channel_wake
from aiteam.api.wake_push import entry, switches
from aiteam.api.wake_push.transport import TransportResult
from aiteam.clock import utc_now
from aiteam.types import HarnessId, WakeReason, WakeStage

from ..identity.world import codex_thread
from .test_codex_receipts import _confirm, _legacy_delivery, _marker

CODEX = HarnessId.CODEX


async def _send(wake, channel, *mentions):
    response = await wake.send(list(mentions), channel=channel)
    assert response.status_code == 201, response.text
    await wake.settled()
    return response.json()["data"]


async def _ack(wake, thread, message, reader):
    await wake.read_as("codex", thread, message["channel"], tool="channel_read_ack",
                       reader=reader, last_read_at=message["created_at"])


async def test_the_whole_group_must_be_read_to_release_a_prompt_consumed_with_wake_off(wake):
    # Given a reminder queued before the upgrade with two names for the same thread.
    thread = codex_thread("ab01")
    name = await wake.codex_session(thread)
    transport = wake.transports[CODEX]
    legacy, marker = await _legacy_delivery(
        wake, thread, [name, "leader-codex"], queue_item_id=str(uuid4()), pointer=True,
    )
    first = legacy.model_dump(mode="json")
    other = await _send(wake, "team:other", name)
    assert transport.delivered == []
    assert {row["mention"] for row in wake.rows() if row["message_id"] == first["id"]} == {name, "leader-codex"}

    # When Codex consumes the input while the switch is off, the hook cannot confirm it.
    await asyncio.to_thread(switches.store_switches, {CODEX: False}, utc_now())
    await _confirm(wake, thread, marker)
    await asyncio.to_thread(switches.store_switches, {CODEX: True}, utc_now())
    assert {row["turn_at"] for row in wake.rows()} == {None}

    # One alias's cursor covers the first message. The other channel still blocks release.
    await _ack(wake, thread, first, "leader-codex")
    assert await wake.repo.get_channel_cursor(name, first["channel"], wake.project_id) is None
    page = await wake.get("/api/channels/team:wake/messages", project_id=wake.project_id, wake_id=marker)
    assert [message["id"] for message in page] == [other["id"]]
    member = await _send(wake, "team:wake", name)
    assert transport.delivered == []
    await _ack(wake, thread, other, name)

    # The old cursor also leaves the newer message in its own channel unread.
    page = await wake.get("/api/channels/team:wake/messages", project_id=wake.project_id, wake_id=marker)
    assert [message["id"] for message in page] == [member["id"]]
    await _ack(wake, thread, member, name)
    await wake.restart()

    # Then a new mention gets its own dispatch, without inventing confirmation for the old group.
    following = await _send(wake, "team:other", name)
    [delivery] = transport.delivered
    rows = wake.rows()
    assert {row["turn_at"] for row in rows} == {None}
    assert {row["merged_into"] for row in rows if row["message_id"] in (other["id"], member["id"])} == {first["id"]}
    [replacement] = [row for row in rows if row["message_id"] == following["id"]]
    assert replacement["merged_into"] is None and replacement["codex_wake_id"] == await _marker(delivery)
    assert replacement["codex_wake_id"] != marker


async def _time_out_prompt_hook(wake, thread, marker):
    def timeout(request):
        raise httpx.ConnectTimeout("injected timeout before the API receives the prompt", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout), base_url="http://fixture") as hook:
        with pytest.raises(httpx.ConnectTimeout):
            await hook.post("/api/notices/pending", json={
                "host": "codex", "event": "UserPromptSubmit", "session_id": thread,
                "cwd": str(wake.root), "codex_wake_id": marker,
            })


@pytest.mark.parametrize("failure", ["hook-timeout", "api-restart", "uncertain-write", "queue-deleted"])
async def test_a_lost_confirmation_allows_a_new_dispatch_at_the_overdue_boundary(wake, monkeypatch, failure):
    # Given a first dispatch. Only a known accepted queue write adds an item to the isolated queue.
    thread = codex_thread("ab02")
    name = await wake.codex_session(thread)
    clock = utc_now()
    monkeypatch.setattr(entry, "utc_now", lambda: clock)
    monkeypatch.setattr(channel_wake, "utc_now", lambda: clock)
    transport = wake.transports[CODEX]
    queue = {}
    deliver = transport.deliver

    async def record_input(target, push):
        result = await deliver(target, push)
        if result.queue_item_id:
            queue[result.queue_item_id] = push.codex_wake_id
        return result

    monkeypatch.setattr(transport, "deliver", record_input)
    item = str(uuid4())
    transport.result = (
        TransportResult(WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN)
        if failure == "uncertain-write"
        else TransportResult(WakeStage.WRITTEN, queue_item_id=item, codex_route="queue_only")
    )
    first = await _send(wake, "team:wake", name)
    [delivery] = transport.delivered
    original_marker = await _marker(delivery)

    # When the prompt cannot be confirmed, the original ledger record stays inconclusive.
    if failure == "api-restart":
        await wake.stop()
        consumed = queue.pop(item)
        await wake.start()
        assert consumed == original_marker
    elif failure != "uncertain-write":
        assert queue.pop(item) == original_marker
        if failure == "hook-timeout":
            await _time_out_prompt_hook(wake, thread, original_marker)

    # A later unread message just before the deadline still shares the pending pointer.
    transport.result = TransportResult(WakeStage.WRITTEN, queue_item_id=str(uuid4()), codex_route="queue_only")
    clock += timedelta(minutes=10) - timedelta(seconds=1)
    recent = await _send(wake, "team:other", name)
    assert len(transport.delivered) == 1

    # Then the next mention at the overdue boundary gets its own input, even across channels.
    clock += timedelta(seconds=1)
    diagnostic = await wake.get("/api/channels/wake-deliveries", message_id=first["id"])
    [status] = diagnostic["rows"]
    assert status["turn_at"] is None
    assert status["codex_wake"]["state"] == ("unknown" if failure == "uncertain-write" else "overdue")
    following = await _send(wake, "team:other", name)
    assert len(transport.delivered) == 2
    assert queue == {transport.result.queue_item_id: await _marker(transport.delivered[-1])}
    rows = {row["message_id"]: row for row in wake.rows()}
    assert rows[recent["id"]]["merged_into"] == first["id"]
    assert rows[following["id"]]["merged_into"] is None
    assert {row["turn_at"] for row in rows.values()} == {None}
