"""Local Codex receipts must identify a particular wake, including concurrent ones."""

import asyncio
import os
import re
from datetime import timedelta
from uuid import UUID, uuid4

import psutil
from testlib import UNHURRIED_S, jump_loop_clock

from aiteam.api import codex_windows
from aiteam.api.routes import channels
from aiteam.api.wake_push import template
from aiteam.api.wake_push.transport import TransportResult
from aiteam.clock import utc_now
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeDelivery, WakeStage

from ..identity.world import cc_session, codex_thread


async def _marker(delivery):
    text = await template.text_for(*delivery)
    match = re.search(r"\n\[AI Team OS wake ([a-f0-9-]{36})\]\Z", text)
    assert match is not None
    return str(UUID(match[1]))


async def _confirm(wake, thread, marker, event="UserPromptSubmit"):
    result = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": event, "session_id": thread, "cwd": str(wake.root), "codex_wake_id": marker,
    })
    assert result.status_code == 200


async def _legacy_delivery(wake, thread, mentions, *, channel="team:wake", queue_item_id=None, pointer=False):
    """Store a historical delivery, including aliases the send route no longer accepts."""
    message = await wake.repo.create_channel_message(
        channel, "peer", "fixture text", mentions=mentions, project_id=wake.project_id,
    )
    wake_id = str(uuid4())
    store = WakePushStore(wake.db_url)
    for name in mentions:
        assert await store.record(WakeDelivery(
            message_id=message.id, message_source="channel", project_id=wake.project_id,
            channel=channel, mention=name, target_harness=HarnessId.CODEX, target_session_id=thread,
            stage=WakeStage.WRITTEN, body_sent=not pointer, codex_wake_id=wake_id, queue_item_id=queue_item_id,
            codex_route="queue_only" if pointer else "",
            decided_at=message.created_at, reserved_at=message.created_at, transport_at=message.created_at,
        ))
    return message, wake_id


async def test_manual_input_and_read_do_not_confirm_a_queued_wake(wake):
    # Given a stored, queued mention.
    thread = codex_thread("99fa")
    name = await wake.codex_session(thread)
    response = await wake.send([name], channel="team:wake")
    assert response.status_code == 201
    await wake.settled()
    assert wake.outcome(name)[0] == "written"

    # When the user starts a separate turn and the agent looks at the channel.
    await wake.prompt(thread, "codex")
    await wake.read_as("codex", thread)
    await wake.settled()

    # Then neither the queue acknowledgement nor the unread cursor moves.
    [row] = wake.rows()
    assert (row["stage"], row["turn_at"]) == ("written", None)
    assert row["read_at"] is not None
    assert await wake.repo.get_channel_cursor(name, "team:wake", wake.project_id) is None


async def test_only_the_tagged_input_confirms_its_own_delivery(wake):
    # Given two queued messages, when the second one enters a turn first,
    # then the first one remains pending and blocks the read cursor.
    thread = codex_thread("99fb")
    name = await wake.codex_session(thread)
    _, first = await _legacy_delivery(wake, thread, [name])
    _, second = await _legacy_delivery(wake, thread, [name])
    await _confirm(wake, codex_thread("fffa"), first)
    await _confirm(wake, thread, first, "Stop")
    await _confirm(wake, thread, second)
    await _confirm(wake, thread, second)
    assert [r["stage"] for r in wake.rows()] == ["written", "delivered"]
    assert await wake.repo.get_channel_cursor(name, "team:wake", wake.project_id) is None
    # A genuine prompt can deliver the SessionStart notices still owed to it.
    await _confirm(wake, thread, first, "SessionStart")
    assert [r["stage"] for r in wake.rows()] == ["delivered", "delivered"]
    cursor = await wake.repo.get_channel_cursor(name, "team:wake", wake.project_id)
    assert cursor is not None
    assert (await wake.repo.count_channel_unread(name, wake.project_id))[0] == []


async def _inventory(wake, **params):
    params.setdefault("include_wakes", True)
    data = await wake.get("/api/channels/identities", project_id=wake.project_id, **params)
    return data["codex_wakes"]


async def test_channel_ack_retires_only_the_read_prefix_of_the_target_backlog(wake, monkeypatch):
    # Two aliases travel in one submission. An ACK of the first message frees
    # its slot before pagination, without clearing a later or different-channel message.
    thread = codex_thread("99f9")
    name = await wake.codex_session(thread)
    item_id = str(uuid4())
    mentions = [name, "leader-codex"]
    first, marker = await _legacy_delivery(wake, thread, mentions, queue_item_id=item_id)
    second, _ = await _legacy_delivery(wake, thread, mentions)
    other, _ = await _legacy_delivery(wake, thread, mentions, channel="team:other")
    at = utc_now() + timedelta(minutes=11)
    monkeypatch.setattr("aiteam.api.session_presence.utc_now", lambda: at)
    monkeypatch.setattr("aiteam.api.routes.channel_wake.utc_now", lambda: at)

    await wake.read_as("codex", thread)
    foreign = await wake.repo.create_project(name="other", root_path=str(wake.tmp_path / "other"))
    for channel, reader, project_id, last_read_at in (
        ("team:wake", name, foreign.id, first.created_at.isoformat()),
        ("team:wake", "peer", wake.project_id, first.created_at.isoformat()),
        ("team:wake", name, wake.project_id, (at - timedelta(days=1)).isoformat()),
    ):
        await wake.read_as("codex", thread, channel, tool="channel_read_ack",
                           reader=reader, project_id=project_id, last_read_at=last_read_at)
    backlog = await _inventory(wake, session_id=thread, limit=1)
    assert (backlog["total"], backlog["truncated"]) == (3, True)
    assert [(row["message_id"], row["state"]) for row in backlog["items"]] == [(first.id, "overdue")]
    [target] = await wake.roster(limit=1)
    assert (target["pending_wakes"], target["oldest_pending_seconds"]) == (3, backlog["items"][0]["age_seconds"])

    await wake.read_as("codex", thread, tool="channel_read_ack", reader=name, last_read_at=first.created_at.isoformat())
    await wake.restart()
    for params in ({}, {"session_id": thread}):
        backlog = await _inventory(wake, limit=1, **params)
        assert (backlog["total"], backlog["truncated"]) == (2, True)
        assert [row["message_id"] for row in backlog["items"]] == [second.id]
    page = await _inventory(wake, session_id=thread, limit=1, wake_offset=1)
    assert (page["total"], page["truncated"]) == (2, False)
    assert [row["message_id"] for row in page["items"]] == [other.id]
    [target] = await wake.roster(limit=1)
    assert (target["pending_wakes"], target["oldest_pending_seconds"]) == (2, backlog["items"][0]["age_seconds"])
    [read] = (await _inventory(wake, message_id=first.id))["items"]
    assert (read["state"], read["queue_item_id"], read["turn_at"]) == ("channel_acknowledged", item_id, None)
    assert read["queued_at"]
    rows = (await wake.get("/api/channels/wake-deliveries", message_id=first.id))["rows"]
    assert {(row["stage"], row["turn_at"], row["codex_wake"]["state"]) for row in rows} == {
        ("written", None, "channel_acknowledged"),
    }
    assert len(rows) == 2

    await _confirm(wake, thread, marker)
    [confirmed] = (await _inventory(wake, message_id=first.id))["items"]
    assert confirmed["state"] == "turn_started" and confirmed["turn_at"]


async def test_sender_and_roster_distinguish_pending_from_overdue(wake, monkeypatch):
    # Given an accepted message, when the confirmation deadline passes,
    # then the sender sees its age, reason and next step without a false acknowledgement.
    thread = codex_thread("99fc")
    name = await wake.codex_session(thread)
    transport = wake.transports[HarnessId.CODEX]
    item_id = str(uuid4())
    transport.result = TransportResult(WakeStage.WRITTEN, queue_item_id=item_id)
    sent = await wake.send([name], channel="team:wake")
    assert sent.status_code == 201, sent.text
    response = sent.json()
    message = response["data"]["id"]
    assert response["wake_lookup"] == {"message_id": message, "project_id": wake.project_id}
    assert response["codex_wakes"]["items"][0]["state"] in {"submitting", "queued"}
    await wake.settled()
    await wake.declare(thread, codex=True, name="wake-reviewer")
    following = await wake.send(["wake-reviewer"], channel="team:other")
    assert following.status_code == 201, following.text
    member = following.json()["data"]["id"]
    await wake.settled()
    assert len(transport.delivered) == 1
    before = await _inventory(wake)
    assert before["total"] == 1 and before["threshold_seconds"] == 600
    [pending] = before["items"]
    assert pending["state"] == "queued" and pending["queue_item_id"] == item_id
    assert pending["thread_id"] == thread and pending["message_id"] == message
    await wake.read_as("codex", thread)
    at = utc_now() + timedelta(minutes=11)
    monkeypatch.setattr("aiteam.api.session_presence.utc_now", lambda: at)
    monkeypatch.setattr("aiteam.api.routes.channel_wake.utc_now", lambda: at)
    backlog = await _inventory(wake, session_id=thread)
    [late] = backlog["items"]
    assert late["state"] == "overdue" and late["age_seconds"] >= 660
    assert late["reason"] == "turn_unconfirmed" and late["next_step"]
    assert await _inventory(wake, session_id=codex_thread("aa11")) == {**backlog, "total": 0, "items": []}
    marker = await _marker(transport.delivered[0])
    assert marker not in str(backlog)
    for message_id, reader in ((message, name), (member, "wake-reviewer")):
        history = await wake.get("/api/channels/wake-deliveries", message_id=message_id)
        [row] = history["rows"]
        assert row["mention"] == reader and row["codex_wake"]["state"] == "overdue"
        assert marker not in str(history)
    # The window and host are now gone. The historical receipt stays queryable.
    wake.windows.clear()
    assert (await _inventory(wake))["total"] == 0
    [closed] = (await _inventory(wake, message_id=message))["items"]
    assert closed["state"] == "window_closed" and closed["queue_item_id"] == item_id
    assert closed["turn_at"] is None and "未确认送达" in closed["notice"]
    for message_id in (message, member):
        history = await wake.get("/api/channels/wake-deliveries", message_id=message_id)
        [row] = history["rows"]
        assert row["codex_wake"]["state"] == "window_closed"
    await _confirm(wake, thread, marker)
    assert (await _inventory(wake))["total"] == 0
    [seen] = (await _inventory(wake, message_id=message))["items"]
    assert seen["state"] == "turn_started" and seen["turn_at"]
    assert all(row["stage"] == "delivered" for row in wake.rows())


async def test_expired_inline_receipt_still_resolves_by_message_id(wake, monkeypatch):
    # Given a receipt query slower than the send's wait, the wait runs out after storage.
    name = await wake.codex_session(codex_thread("99af"))
    item_id = str(uuid4())
    transport = wake.transports[HarnessId.CODEX]
    transport.result = TransportResult(WakeStage.WRITTEN, queue_item_id=item_id)

    async def blocked(*args, **kwargs):
        await jump_loop_clock(UNHURRIED_S + 1)
        await asyncio.Event().wait()

    with monkeypatch.context() as slow:
        slow.setattr(channels.receipts, "inventory", blocked)
        async with asyncio.timeout(3 * UNHURRIED_S):
            result = (await wake.send([name])).json()
    assert result["codex_wakes"] is None
    assert result["wake_lookup"] == {"message_id": result["data"]["id"], "project_id": wake.project_id}

    # When the caller follows the lookup, the original job has still run exactly once.
    await wake.settled()
    page = await wake.get("/api/channels/identities", **result["wake_lookup"])
    [pending] = page["codex_wakes"]["items"]
    assert (pending["state"], pending["queue_item_id"]) == ("queued", item_id)
    assert len(transport.delivered) == 1


async def test_channel_ack_after_interrupted_submission_leaves_other_target_pending(wake, monkeypatch):
    first, other = codex_thread("99f7"), codex_thread("99f8")
    first_name = await wake.codex_session(first)
    other_name = await wake.codex_session(other)

    async def deliver(target, push):
        if target.session_id == first:
            raise asyncio.CancelledError
        return TransportResult(WakeStage.WRITTEN, queue_item_id=str(uuid4()))

    monkeypatch.setattr(wake.transports[HarnessId.CODEX], "deliver", deliver)
    sent = await wake.send([first_name, other_name], channel="team:wake")
    assert sent.status_code == 201, sent.text
    message = sent.json()["data"]
    async def states():
        return {row["thread_id"]: row["state"]
                for row in (await _inventory(wake, message_id=message["id"]))["items"]}

    # The first delivery's cancel ends the push job; the other may still be writing its row.
    async with asyncio.timeout(UNHURRIED_S):
        while await states() != {first: "submitting", other: "queued"}:
            await asyncio.sleep(0.01)

    await wake.read_as("codex", first, tool="channel_read_ack",
                       reader=first_name, last_read_at=message["created_at"])
    [pending] = (await _inventory(wake))["items"]
    assert pending["thread_id"] == other
    addressed = (await _inventory(wake, message_id=message["id"], session_id=first))["items"]
    [read] = addressed
    assert (read["state"], read["queued_at"], read["turn_at"], read["queue_item_id"]) == (
        "channel_acknowledged", None, None, None,
    )
    assert wake.outcome(first_name)[0] == "attempted"


async def test_prompt_before_cli_exit_cannot_be_lost_or_overwritten(wake, monkeypatch):
    # Given a target which reports the prompt while its CLI is still returning,
    # when the producer then finishes, the stronger input observation survives.
    thread = codex_thread("99fd")
    name = await wake.codex_session(thread)
    item = str(uuid4())

    async def consume_before_exit(target, push):
        await _confirm(wake, thread, await _marker((target, push)))
        return TransportResult(WakeStage.WRITTEN, queue_item_id=item)

    monkeypatch.setattr(wake.transports[HarnessId.CODEX], "deliver", consume_before_exit)
    sent = (await wake.send([name], channel="team:wake")).json()
    await wake.settled()
    [row] = (await _inventory(wake, message_id=sent["data"]["id"]))["items"]
    assert (row["state"], row["queue_item_id"]) == ("turn_started", item)
    assert await wake.repo.get_channel_cursor(name, "team:wake", wake.project_id) is None
    assert (await wake.repo.count_channel_unread(name, wake.project_id))[0][0]["count"] == 1


async def test_mcp_sender_can_recheck_one_submission_after_an_api_restart(wake, monkeypatch):
    from fastmcp import FastMCP

    from aiteam.mcp.tools import channels

    thread = codex_thread("99fe")
    name = await wake.codex_session(thread)
    loop = asyncio.get_running_loop()

    def api_call(method, path, data=None):
        request = wake.client.request(method, path, json=data)
        response = asyncio.run_coroutine_threadsafe(request, loop).result(15)
        assert response.is_success, response.text
        return response.json()

    monkeypatch.setattr(channels, "_api_call", api_call)
    monkeypatch.setattr(channels, "_resolve_project_id", lambda project: project or wake.project_id)
    mcp = FastMCP("wake-receipt")
    channels.register(mcp)

    async def call(name, arguments):
        return (await mcp.call_tool(name, arguments)).structured_content

    # The same text and recipient can get a new submission once the previous wake is confirmed.
    inputs = {"channel": "team:wake", "message": "private fixture", "mentions": [name]}
    sent = await call("channel_send", inputs)
    await wake.settled()
    await _confirm(wake, thread, await _marker(wake.transports[HarnessId.CODEX].delivered[0]))
    other = await call("channel_send", inputs)
    await wake.settled()
    await wake.restart()
    second = (await call("channel_who", {"session_id": thread, "limit": 1}))["data"]["codex_wakes"]
    assert second["total"] == 1
    assert second["items"][0]["message_id"] == other["data"]["id"]
    confirmed = (await call("channel_who", sent["wake_lookup"]))["data"]["codex_wakes"]
    assert confirmed["items"][0]["state"] == "turn_started"
    assert "private fixture" not in str(confirmed) + str(second)
    foreign = await wake.repo.create_project(name="other", root_path=str(wake.tmp_path / "elsewhere"))
    query = {**sent["wake_lookup"], "project_id": foreign.id}
    assert (await call("channel_who", query))["data"]["codex_wakes"]["items"] == []


async def test_unknown_turn_state_does_not_imply_five_idle_misses(wake, monkeypatch):
    for index in range(5):
        thread = codex_thread(f"99f{index}")
        name = await wake.codex_session(thread)
        await wake.send([name], channel="team:wake")
        await wake.settled()
        await wake.prompt(thread, "codex")
        await wake.read_as("codex", thread)
    at = utc_now() + timedelta(minutes=11)
    monkeypatch.setattr("aiteam.api.routes.settings.utc_now", lambda: at)
    report = (await wake.client.get("/api/settings/wake-push")).json()
    assert report["hosts"]["codex"]["health"] == "idle"
    assert (await _inventory(wake))["total"] == 5


async def test_switched_off_target_is_not_reported_as_a_successful_wake(wake):
    name = await wake.codex_session(codex_thread("bbed"))
    for cc in (False, True):
        await wake.client.put("/api/settings/wake-push", json={"cc_enabled": cc, "codex_enabled": False})
        response = (await wake.send([name])).json()
        assert response["message"] == "Message stored"
        assert response["wake_note"] and "未安排" in response["wake_note"]
        await wake.settled()
    assert wake.rows() == []


async def test_failed_transport_is_queryable_but_not_counted_as_queued(wake):
    name = await wake.codex_session(codex_thread("bbee"))
    wake.transports[HarnessId.CODEX].result = TransportResult(WakeStage.FAILED, reason="queue_error")
    response = (await wake.send([name])).json()
    await wake.settled()
    await wake.read_as("codex", codex_thread("bbee"), "team:identity", tool="channel_read_ack",
                       reader=name, last_read_at=response["data"]["created_at"])
    assert (await _inventory(wake))["total"] == 0
    [item] = (await _inventory(wake, message_id=response["data"]["id"]))["items"]
    assert (item["state"], item["reason"], item["queued_at"]) == ("failed", "queue_error", None)
    assert item["next_step"]


async def test_summary_needs_its_sender_and_positive_evidence_before_hiding_a_closed_window(wake, monkeypatch):
    # Two real host headers use the same display name, so it cannot identify the sender.
    thread = codex_thread("bbdd")
    name = await wake.codex_session(thread)
    alice, bob = cc_session("aa33"), cc_session("bb44")
    await wake.cc_session(alice)
    await wake.cc_session(bob)
    for sender in (alice, bob, bob):
        await wake.send_as("cc", sender, [name], sender="common-name")
    other_name = await wake.codex_session(codex_thread("bbde"))
    await wake.send_as("cc", bob, [other_name], sender="common-name")

    async def who(sender):
        headers = {"X-CC-Session-Id": sender} if sender else {}
        return await wake.get("/api/channels/identities", project_id=wake.project_id, headers=headers)

    alice_view = await who(alice)
    assert alice_view["my_pending_wakes"]["count"] == 1
    assert (await who(bob))["my_pending_wakes"]["count"] == 2
    assert "my_pending_wakes" not in await who("")
    assert "codex_wakes" not in alice_view
    assert {item["codex_window"]["thread_id"]: item["pending_wakes"]
            for item in alice_view["items"] if "codex_window" in item} == {
        thread: 1, codex_thread("bbde"): 1,
    }
    wake.windows.clear()
    leader, = await wake.repo.find_session_leaders(thread)
    started = codex_windows.codex_process_start(psutil.Process())
    await wake.repo.update_agent(leader.id, codex_host_pid=os.getpid(), codex_host_started_at=started)
    later = utc_now() + timedelta(minutes=11)
    monkeypatch.setattr("aiteam.api.session_presence.utc_now", lambda: later)
    # Closing the UI alone is insufficient when the same host is still alive.
    assert (await who(alice))["my_pending_wakes"]["oldest_seconds"] >= 660
    await wake.repo.update_agent(leader.id, codex_host_started_at=started - 1)
    assert "my_pending_wakes" not in await who(alice)
    assert (await _inventory(wake))["total"] == 0
    # A partial scan cannot establish that the window has really gone away.
    monkeypatch.setattr(codex_windows, "discover", lambda **_: codex_windows.WindowSnapshot({}, False))
    assert (await _inventory(wake))["total"] == 2
