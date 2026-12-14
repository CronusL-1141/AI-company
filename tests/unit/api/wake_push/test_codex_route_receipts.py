"""A Codex wake receipt describes only what the sender can establish."""

import asyncio
from datetime import UTC, datetime, timedelta
from io import BytesIO
from urllib.response import addinfourl
from uuid import uuid4

import pytest
from fastmcp import FastMCP

from aiteam.api.routes import channels as channel_routes
from aiteam.api.wake_push.receipts import receipt
from aiteam.api.wake_push.transport import TransportResult
from aiteam.mcp import _base
from aiteam.mcp.tools import channels
from aiteam.types import HarnessId, WakeDelivery, WakeReason, WakeStage

from ..identity.world import codex_thread

_AT = datetime(2026, 12, 14, tzinfo=UTC)


def _delivery(**outcome) -> WakeDelivery:
    return WakeDelivery(
        message_id="second", message_source="channel", project_id="project",
        channel="team:wake", mention="codex-review", target_harness="codex",
        target_session_id="thread", codex_wake_id=str(uuid4()), body_sent=False,
        decided_at=_AT, reserved_at=_AT, **outcome,
    )


def test_independent_window_acknowledges_only_queueing():
    # Given a standalone window that accepted a pointer to the stored message,
    # when the sender checks the receipt before a matching prompt,
    # then it only claims queueing and describes the limits of this window.
    result = receipt(_delivery(stage=WakeStage.WRITTEN, codex_route="queue_only", transport_at=_AT), _AT)
    assert (result["state"], result["codex_route"], result["queued_at"]) == ("queued", "queue_only", _AT)
    assert "只能排队" in result["notice"]
    assert "中断后无法自动恢复" in result["notice"]
    assert "长回合中无法从队列插入" in result["notice"]


@pytest.mark.parametrize(("route", "notice"), [("queue", "空闲时已入队"), ("resume", "从最早的队首开始")])
def test_queue_paths_stay_queued_until_the_matching_hook(route, notice):
    row = _delivery(stage=WakeStage.WRITTEN, codex_route=route, transport_at=_AT)
    result = receipt(row, _AT)
    assert (result["state"], result["codex_route"], result["queued_at"], result["turn_at"]) == (
        "queued", route, _AT, None,
    )
    assert notice in result["notice"]


def test_paused_shared_window_is_not_reported_as_an_independent_window():
    result = receipt(_delivery(stage=WakeStage.WRITTEN, codex_route="queue_only", target_idle=False,
                               reason=WakeReason.SOCKET_INVALID, transport_at=_AT), _AT)
    assert result["state"] == "queued"
    assert result["reason"] == "socket_invalid"
    assert "未确认恢复" in result["notice"] and "独立窗口" not in result["notice"]


def test_steer_receipt_has_no_queue_timestamp_even_after_confirmation():
    row = _delivery(stage=WakeStage.WRITTEN, codex_route="steer", transport_at=_AT)
    accepted = receipt(row, _AT)
    assert (accepted["state"], accepted["queued_at"], accepted["turn_at"]) == ("accepted", None, None)
    assert "已追加到当前回合" in accepted["notice"]
    assert "尚无提示钩子确认" in accepted["notice"]

    overdue = receipt(row, _AT + timedelta(minutes=11))
    assert (overdue["state"], overdue["queued_at"], overdue["turn_at"]) == ("overdue", None, None)

    turn_at = _AT + timedelta(seconds=1)
    confirmed = receipt(row.model_copy(update={"stage": WakeStage.DELIVERED, "turn_at": turn_at}), turn_at)
    assert (confirmed["state"], confirmed["queued_at"], confirmed["turn_at"]) == ("turn_started", None, turn_at)
    assert "根会话提示钩子已确认" in confirmed["notice"]
    assert "模型采样和信道正文的已读状态需分别确认" in confirmed["notice"]


def test_write_uncertainty_is_reported_separately_from_restart_uncertainty():
    unconfirmed = _delivery(stage=WakeStage.ATTEMPTED, codex_route="resume", reason=WakeReason.CODEX_WRITE_UNCERTAIN)
    result = receipt(unconfirmed, _AT)
    assert (result["state"], result["reason"], result["queued_at"]) == ("unknown", "codex_write_uncertain", None)
    assert "避免重复发送" in result["next_step"]

    restart = _delivery(stage=WakeStage.WRITTEN, codex_route="resume", transport_at=_AT,
                        reason=WakeReason.CODEX_QUEUE_START_UNCERTAIN)
    result = receipt(restart, _AT)
    assert (result["state"], result["reason"], result["queued_at"]) == ("queued", "codex_queue_start_uncertain", _AT)
    assert "已入队，恢复回合的结果待核实" in result["notice"]


def test_pending_route_can_age_into_unknown_without_claiming_native_queueing():
    row = _delivery(stage=WakeStage.ATTEMPTED, codex_route="pending")
    submitting = receipt(row, _AT)
    assert (submitting["state"], submitting["reason"], submitting["queued_at"]) == (
        "submitting", "transport_pending", None,
    )
    unknown = receipt(row, _AT + timedelta(minutes=31))
    assert (unknown["state"], unknown["reason"], unknown["queued_at"]) == ("unknown", "transport_unconfirmed", None)
    assert "没有收到提交结果" in unknown["next_step"]


async def test_mcp_send_and_lookup_share_the_persisted_merged_wake(wake, monkeypatch):
    # Given the synchronous MCP tools over a real API with an isolated wake transport.
    # Assert the inline merge contract even when a loaded runner delays a database read.
    monkeypatch.setattr(channel_routes, "_WAKE_RECEIPT_SECONDS", 3.0)
    loop = asyncio.get_running_loop()

    def open_api(request, timeout):
        pending = wake.client.request(request.method, request.full_url, content=request.data,
                                      headers=request.header_items())
        response = asyncio.run_coroutine_threadsafe(pending, loop).result(timeout)
        response.raise_for_status()
        return addinfourl(BytesIO(response.content), response.headers, request.full_url, response.status_code)

    monkeypatch.setattr(_base, "open_api", open_api)
    monkeypatch.setenv("AITEAM_API_URL", str(wake.client.base_url).rstrip("/"))
    mcp = FastMCP("codex-route-receipts")
    channels.register(mcp)
    thread = codex_thread("a710")
    name = await wake.codex_session(thread)
    native_item = str(uuid4())
    transport = wake.transports[HarnessId.CODEX]
    transport.result = TransportResult(WakeStage.WRITTEN, codex_route="queue_only", queue_item_id=native_item)

    async def call(tool, arguments):
        result = (await mcp.call_tool(tool, arguments)).structured_content
        assert result["success"] is True, result
        return result

    # When two messages are sent to a thread that still has a pending wake.
    arguments = {"channel": "team:wake", "message": "Private fixture text", "mentions": [name],
                 "project_id": wake.project_id}
    first = await call("channel_send", arguments)
    await wake.settled()
    second = await call("channel_send", arguments)
    await wake.restart()

    # Then the second synchronous send shows the merge and its follow-up lookup resolves it.
    [merged] = second["codex_wakes"]["items"]
    assert "已合并到第 1 条待处理的唤醒" in merged["notice"]
    assert "未安排唤醒" not in second["wake_note"]
    assert merged["merged_into"] == first["data"]["id"]
    assert merged["merged_wake_lookup"] == first["wake_lookup"]
    assert (merged["state"], merged["queued_at"], merged["queue_item_id"]) == ("queued", None, None)

    looked_up = (await call("channel_who", second["wake_lookup"]))["data"]["codex_wakes"]
    [persistent_merge] = looked_up["items"]
    assert persistent_merge["merged_wake_lookup"] == merged["merged_wake_lookup"]
    root = (await call("channel_who", merged["merged_wake_lookup"]))["data"]["codex_wakes"]
    [queued] = root["items"]
    assert (queued["codex_route"], queued["state"], queued["queue_item_id"]) == ("queue_only", "queued", native_item)
    assert queued["queued_at"]
    backlog = (await call("channel_who", {"project_id": wake.project_id, "session_id": thread}))["data"]["codex_wakes"]
    assert backlog["total"] == 1
    assert len(transport.delivered) == 1
    assert arguments["message"] not in str(looked_up)

    # A separate prompt leaves both messages pending. Only the matching prompt confirms the wake.
    await wake.prompt(thread, "codex")
    fresh = (await call("channel_who", second["wake_lookup"]))["data"]["codex_wakes"]
    assert fresh["items"][0]["state"] == "queued"
    _, pointer = transport.delivered[0]
    incoming = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": thread,
        "cwd": str(wake.root), "codex_wake_id": pointer.codex_wake_id,
    })
    incoming.raise_for_status()
    await wake.restart()

    for sent in (first, second):
        latest = (await call("channel_who", sent["wake_lookup"]))["data"]["codex_wakes"]
        [confirmed] = latest["items"]
        assert confirmed["state"] == "turn_started" and confirmed["turn_at"]
        assert "根会话提示钩子已确认" in confirmed["notice"]
    unread = (await call("channel_unread", {"reader": name, "project_id": wake.project_id}))["data"]
    assert unread["total"] == 2
    monkeypatch.setattr(_base, "_current_project_id", lambda: wake.project_id)
    batch = await call("channel_read", {"channel": "team:wake", "wake_id": pointer.codex_wake_id})
    assert [message["id"] for message in batch["data"]] == [first["data"]["id"], second["data"]["id"]]
    assert (await call("channel_unread", {"reader": name, "project_id": wake.project_id}))["data"]["total"] == 2
