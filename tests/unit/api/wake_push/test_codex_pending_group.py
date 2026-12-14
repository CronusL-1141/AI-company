"""Local channel sends for one Codex root share a pending reminder."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from aiteam.api.wake_push import codex, codex_protocol, registry
from aiteam.api.wake_push.template import text_for
from aiteam.api.wake_push.transport import TransportResult
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import HarnessId, SessionLaunch, WakeStage

from ..identity.world import codex_thread
from .test_codex_receipts import _confirm, _marker
from .test_window_roster import _observe, _view, _writer


async def test_one_pending_reminder_covers_unread_mentions_across_channels(wake):
    # Given a queued OS reminder, when a separate channel mentions the same root,
    # then the original marker opens both messages, without advancing either cursor.
    name = await wake.codex_session(codex_thread("af5a"))
    messages = []
    for channel in ("team:first", "team:second"):
        sent = (await wake.send([name], channel=channel)).json()
        messages.append(sent["data"]["id"])
        await wake.settled()

    [delivery] = wake.transports[HarnessId.CODEX].delivered
    assert (delivery[1].content, delivery[1].sender, delivery[1].mention) == ("", "", name)
    marker = await _marker(delivery)
    page = await wake.get("/api/channels/team:first/messages", wake_id=marker, project_id=wake.project_id)
    assert [row["id"] for row in page] == messages
    text = await text_for(*delivery)
    assert f'channel_read(channel="team:first", wake_id="{marker}", limit=200)' in text
    assert "channel_read_ack(" in text
    assert f'reader="{name}", project_id="{wake.project_id}"' in text
    assert "<wake_reader>" not in text
    assert "hello" not in text
    for channel in ("team:first", "team:second"):
        assert await wake.repo.get_channel_cursor(name, channel, wake.project_id) is None


async def test_group_returns_only_the_addressed_reader_for_each_message(wake):
    # The messages mention another session too. Its name must not be used to ACK this group.
    thread = codex_thread("a19e")
    name = await wake.codex_session(thread)
    other = await wake.cc_session("b035310e-1f35-4236-abe2-c50a06092caf")
    first = await wake.send([other, f"@{name}"], channel="team:first")
    assert first.status_code == 201, first.text
    await wake.settled()
    await wake.declare(thread, codex=True, name="codex-reviewer")
    second = await wake.send([other, "@codex-reviewer"], channel="team:second")
    assert second.status_code == 201, second.text
    await wake.settled()
    [delivery] = wake.transports[HarnessId.CODEX].delivered
    assert delivery[1].mention == name
    url = "/api/channels/team:first/messages"
    page = await wake.get(url, wake_id=await _marker(delivery), project_id=wake.project_id)
    assert [(m["channel"], m["wake_reader"]) for m in page] == [
        ("team:first", name), ("team:second", "codex-reviewer"),
    ]
    [ordinary] = await wake.get(url)
    assert "wake_reader" not in ordinary


async def test_group_reads_are_anchored_scoped_and_paginate_unread_messages(wake):
    # Given one recipient and an unrelated message in the starting channel.
    thread = codex_thread("aa13")
    name = await wake.codex_session(thread)
    sent = []
    for channel in ("team:early", "team:later"):
        result = await wake.send([name], channel=channel)
        assert result.status_code == 201, result.text
        sent.append(result.json()["data"])
        await wake.settled()
    await wake.send([], channel="team:early")
    await wake.settled()
    [delivery] = wake.transports[HarnessId.CODEX].delivered
    params = {"project_id": wake.project_id, "wake_id": await _marker(delivery), "limit": 1}
    url = "/api/channels/team:early/messages"
    assert await wake.get(url, **{**params, "project_id": str(uuid4())}) == []
    assert await wake.get("/api/channels/team:later/messages", **params) == []
    assert await wake.get(url, **{**params, "wake_id": str(uuid4())}) == []
    for offset, message in enumerate(sent):
        page = (await wake.client.get(url, params={**params, "wake_offset": offset})).json()
        assert page["total"] == 2
        assert [m["id"] for m in page["data"]] == [message["id"]]
        assert page["data"][0]["wake_reader"] == name
    # Reading one channel retires only that message, even after a restart.
    await wake.read_as("codex", thread, "team:early", tool="channel_read_ack",
                       reader=name, last_read_at=sent[0]["created_at"])
    await wake.restart()
    assert [m["id"] for m in await wake.get(url, **params)] == [sent[1]["id"]]
    for invalid in ({"wake_offset": 1}, {"wake_id": ""}, {"wake_id": params["wake_id"]},
                    {**params, "since": sent[0]["created_at"]}):
        assert (await wake.client.get(url, params=invalid)).status_code in (400, 422)


async def _shared_window(wake, monkeypatch, bound):
    # Given the same live UI and backend after a possible switch to a new root.
    thread = codex_thread("af5b")
    name = await wake.codex_session(thread)
    launch = SessionLaunch(
        host="codex", cwd=str(wake.root), project_id=wake.project_id if bound != "other_project" else str(uuid4()),
        prompt="fixture", status="arrived", session_id=thread if bound != "switched_root" else codex_thread("af5c"),
    )
    if bound != "unknown":
        await SessionLaunchStore(wake.repo.db_url).create(launch)
    endpoint = wake.tmp_path / "s"
    view = replace(_view(wake, 99, thread, mode="app-server"), launch_id=launch.id,
                   shared_socket=endpoint, reason="dedicated-launch-root")
    _observe(monkeypatch, [view], [replace(_writer(view, daemon_pid=81), launch_id=launch.id)])
    monkeypatch.setitem(registry.TRANSPORTS, HarnessId.CODEX, codex.TRANSPORT)
    return thread, name, endpoint


@pytest.mark.parametrize("bound", ["original", "switched_root", "other_project", "unknown"])
async def test_only_the_arrived_os_root_can_use_the_shared_server(wake, monkeypatch, bound):
    thread, name, endpoint = await _shared_window(wake, monkeypatch, bound)
    routes = []

    async def submit(socket_path, thread_id, text, wake_id, *, expected_peer_pid, verify):
        routes.append((socket_path, thread_id, expected_peer_pid, await verify(), wake_id in text))
        return TransportResult(WakeStage.WRITTEN, codex_route="steer", target_idle=False)

    async def cli(*args, **kwargs):
        routes.append("unexpected CLI")
        return TransportResult(WakeStage.FAILED)

    monkeypatch.setattr(codex_protocol, "submit", submit)
    monkeypatch.setattr(codex, "queue", cli)
    # When another session mentions this thread, only its actual launch may accept.
    await wake.send([name])
    await wake.settled()
    assert routes == ([(endpoint, thread, 81, True, True)] if bound == "original" else []), wake.outcome(name)


@pytest.mark.parametrize("route", ["queue", "resume", "steer"])
async def test_later_mention_can_restart_a_paused_queue_but_never_repeat_input(wake, monkeypatch, route):
    # Given an accepted reminder, possibly behind other work that was then interrupted.
    thread, name, endpoint = await _shared_window(wake, monkeypatch, "original")
    writes = []
    item = None if route == "steer" else str(uuid4())

    async def submit(*args, **kwargs):
        writes.append("input")
        return TransportResult(WakeStage.WRITTEN, queue_item_id=item, codex_route=route)

    async def resume(path, target, *, expected_peer_pid, verify):
        writes.append((path, target, expected_peer_pid, await verify()))
        return True

    monkeypatch.setattr(codex_protocol, "submit", submit)
    monkeypatch.setattr(codex_protocol, "resume_pending", resume)
    for _ in range(2):
        await wake.send([name])
        await wake.settled()
    expected = [] if route == "steer" else [(endpoint, thread, 81, True)]
    assert writes == ["input", *expected]
    first, later = wake.rows()
    assert first["queue_item_id"] == later["queue_item_id"] == item
    assert first["codex_route"] == later["codex_route"] == ("steer" if item is None else "resume")


@pytest.mark.parametrize("confirmation", ["turn", "ack"])
async def test_merges_share_one_resume_and_recheck_confirmation_before_start(wake, monkeypatch, confirmation):
    # The queue stalls after one accepted input. Two channels send while a resume is in flight.
    thread, name, _ = await _shared_window(wake, monkeypatch, "original")
    started, proceed = asyncio.Event(), asyncio.Event()
    actions = []
    marker = None

    async def submit(path, target, text, wake_id, **kwargs):
        nonlocal marker
        marker = wake_id
        actions.append("submit")
        return TransportResult(WakeStage.WRITTEN, queue_item_id=str(uuid4()), codex_route="queue")

    async def resume(path, target, *, expected_peer_pid, verify):
        actions.append("check")
        started.set()
        await proceed.wait()
        actions.append("resume" if await verify() else "stop")
        return actions[-1] == "resume"

    monkeypatch.setattr(codex_protocol, "submit", submit)
    monkeypatch.setattr(codex_protocol, "resume_pending", resume)
    await wake.send([name])
    await wake.settled()
    assert marker
    try:
        await wake.send([name], channel="team:second")
        await asyncio.wait_for(started.wait(), timeout=5)
        await wake.send([name], channel="team:third")
        # The recipient catches up between reading the queue and starting its head.
        if confirmation == "turn":
            await _confirm(wake, thread, marker)
        else:
            for channel in ("team:identity", "team:second", "team:third"):
                [message] = await wake.get(f"/api/channels/{channel}/messages")
                await wake.read_as("codex", thread, channel, tool="channel_read_ack",
                                   reader=name, last_read_at=message["created_at"])
    finally:
        proceed.set()
    await wake.settled()
    assert actions == ["submit", "check", "stop"]
    stage = "delivered" if confirmation == "turn" else "written"
    assert [row["stage"] for row in wake.rows()] == [stage] * 3
    assert {row["codex_route"] for row in wake.rows()} == {"queue"}
