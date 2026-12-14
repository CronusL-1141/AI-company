"""Wake push without a real transport (docs/wake-layer-relocation-design.md section 11 A).

Every case runs the real app: hosts send through the channel route with their MCP
headers, hook events go through the hook route, prompts through the notice route,
and what the push code did is read back from the database file. The transports are
recording ones registered the way a transport module is.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta

import pytest

from aiteam.api.routes import channel_wake
from aiteam.api.routes import notices as notices_route
from aiteam.api.routes import settings as settings_route
from aiteam.api.wake_push import addressing, entry, registry, switches
from aiteam.api.wake_push.entry import WakeOrigin, wake_on_message
from aiteam.api.wake_push.transport import TransportResult
from aiteam.clock import utc_now
from aiteam.services.notices.detectors import DetectContext
from aiteam.services.notices.detectors.wake_push import WakePushDetector
from aiteam.sync import context as sync_context
from aiteam.types import ChannelMessage, HarnessId, WakeReason, WakeSender, WakeSource, WakeStage

from ..identity.world import cc_session, codex_thread
from .world import CC_TOOLS, CODEX_TOOLS

CC, CODEX = HarnessId.CLAUDE_CODE, HarnessId.CODEX


async def _status(wake) -> dict:
    response = await wake.client.get("/api/settings/wake-push")
    assert response.status_code == 200, response.text
    return response.json()["hosts"]


async def _pair(wake, cc_prefix: str = "3ca3", codex_tail: str = "aaaa") -> tuple[str, str, str, str]:
    cc, thread = cc_session(cc_prefix), codex_thread(codex_tail)
    return cc, await wake.cc_session(cc), thread, await wake.codex_session(thread)


def _context(wake, session_id: str, now) -> DetectContext:
    return DetectContext(host="cc", event="SessionStart", source="startup", session_id=session_id,
                         cwd=str(wake.root), project_id=wake.project_id, facts={}, now=now, repo=wake.repo)


def _later(monkeypatch, module, minutes: float) -> None:
    monkeypatch.setattr(module, "utc_now", lambda: utc_now() + timedelta(minutes=minutes))


# -- switches and availability -------------------------------------------------------


async def test_no_transport_in_the_build_means_unavailable_and_no_rows(wake, monkeypatch):
    """Empty settings read as on; without a transport neither side is live, and nothing is recorded."""
    monkeypatch.delitem(registry.TRANSPORTS, CC)
    monkeypatch.delitem(registry.TRANSPORTS, CODEX)
    await switches.start({})
    hosts = await _status(wake)
    for host in ("claude-code", "codex"):
        assert hosts[host]["enabled"] is True
        assert (hosts[host]["available"], hosts[host]["unavailable_reason"], hosts[host]["live"]) == (
            False, "no_transport", False)
    _, cc_name, thread, _ = await _pair(wake)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.rows() == [] and wake.bindings() == []


async def test_switches_persist_across_a_restart_and_keep_their_changes(wake):
    response = await wake.client.put("/api/settings/wake-push", json={"cc_enabled": False})
    assert response.status_code == 200
    assert response.json()["hosts"]["claude-code"]["enabled"] is False
    await wake.client.put("/api/settings/wake-push", json={"cc_enabled": False})  # no change
    stored = json.loads((wake.tmp_path / "wake_config.json").read_text())
    assert stored["wake_push_cc_enabled"] is False
    assert [(c["host"], c["enabled"]) for c in stored["wake_push_changes"]] == [("claude-code", False)]
    await wake.restart()
    hosts = await _status(wake)
    assert (hosts["claude-code"]["enabled"], hosts["codex"]["enabled"]) == (False, True)
    assert (await wake.client.get("/api/settings/wake-push")).json()["changes"][0]["enabled"] is False


async def test_both_switches_off_leave_no_trace(wake, monkeypatch):
    addressed = []
    real = addressing.address

    async def counting(*args, **kwargs):
        addressed.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(addressing, "address", counting)
    cc, cc_name, thread, codex_name = await _pair(wake)
    await wake.client.put("/api/settings/wake-push", json={"cc_enabled": False, "codex_enabled": False})
    await wake.send_as("codex", thread, [cc_name])
    await wake.send_as("cc", cc, [codex_name])
    await wake.read_as("cc", cc)
    await wake.prompt(cc)
    await wake.settled()
    assert wake.rows() == [] and wake.bindings() == [] and addressed == []


async def test_one_switch_off_leaves_that_side_out(wake, transports):
    cc, cc_name, thread, codex_name = await _pair(wake)
    await wake.client.put("/api/settings/wake-push", json={"cc_enabled": False})
    await wake.send_as("codex", thread, [cc_name])
    await wake.send_as("cc", cc, [codex_name])
    assert [(row["mention"], row["stage"]) for row in wake.rows()] == [(codex_name, "written")]
    await wake.read_as("cc", cc, tool="channel_read_ack", reader=cc_name)
    await wake.read_as("codex", thread)
    assert {row["harness"] for row in wake.bindings()} == {"codex"}


async def test_availability_reasons(wake, monkeypatch):
    assert switches._several_workers([["uvicorn", "aiteam.api.app:create_app", "--workers", "4"]], {}.get)
    assert not switches._several_workers([["python", "-m", "uvicorn", "--workers=1"]], {}.get)
    assert switches._several_workers([[]], {"WEB_CONCURRENCY": "2"}.get)
    assert not switches._several_workers([["uvicorn", "--workers", "1"]], {"WEB_CONCURRENCY": "4"}.get)

    sync_context.set_process_node("node-a", "edge")
    try:
        await switches.start({})
    finally:
        sync_context.set_process_node("", "standalone")
    assert (await _status(wake))["codex"]["unavailable_reason"] == "sync_node"



@pytest.mark.parametrize(("command_lines", "env", "beyond"), [
    ([["python3", "-m", "aiteam", "up", "--host", "0.0.0.0"]], {}, True),
    ([["uvicorn", "aiteam.api.app:create_app", "--host=0.0.0.0"]], {}, True),
    ([["python3", "-m", "aiteam", "up"]], {}, False),  # aiteam up and uvicorn default to loopback
    ([["python3", "-m", "uvicorn", "aiteam.api.app:create_app", "--host", "127.0.0.1"]], {}, False),
    ([["uvicorn", "aiteam.api.app:create_app"]], {"UVICORN_HOST": "0.0.0.0"}, True),
    ([["uvicorn", "aiteam.api.app:create_app", "--host"]], {}, True),  # unreadable: not confirmed loopback
    ([["python3", "worker"], ["aiteam", "up", "--reload", "--host", "0.0.0.0"]], {}, True),  # the parent's
    # The launcher's precedence: an explicit --host over UVICORN_HOST, the last one given, the nearest launch.
    ([["uvicorn", "aiteam.api.app:create_app", "--host", "127.0.0.1"]], {"UVICORN_HOST": "0.0.0.0"}, False),
    ([["uvicorn", "aiteam.api.app:create_app", "--host=0.0.0.0", "--host", "127.0.0.1"]], {}, False),
    ([["uvicorn", "aiteam.api.app:create_app", "--host=127.0.0.1"], ["sh", "--host", "0.0.0.0"]], {}, False),
], ids=["up-all", "uvicorn-all", "up-default", "uvicorn-loopback", "env", "no-value", "reload-parent",
        "argument-over-env", "last-given", "own-over-parent"])
def test_the_listen_address_is_read_from_the_launch(command_lines, env, beyond):
    assert switches._listens_beyond_loopback(command_lines, env.get) is beyond


async def test_a_listener_beyond_loopback_keeps_everything_off_from_startup(wake, monkeypatch):
    """Until the API is known to listen on loopback only: no observation, no intro, no takeover."""
    monkeypatch.setattr(switches, "_command_lines", lambda: [["python3", "-m", "aiteam", "up", "--host", "0.0.0.0"]])
    await switches.start({})
    hosts = await _status(wake)
    assert {host: (state["available"], state["unavailable_reason"], state["live"])
            for host, state in hosts.items()} == dict.fromkeys(hosts, (False, "non_loopback", False))
    assert await WakePushDetector().detect(_context(wake, "s", utc_now())) == []
    cc, cc_name, thread, codex_name = await _pair(wake)
    await wake.send_as("cc", cc, [codex_name])
    await wake.send_as("codex", thread, [cc_name])
    assert wake.rows() == [] and wake.bindings() == []


# -- addressing ------------------------------------------------------------------------


async def test_a_sole_holder_is_pushed_and_the_row_says_so(wake, transports):
    cc, cc_name, thread, _ = await _pair(wake)
    message_id = await wake.send_as("codex", thread, [f"@{cc_name}", cc_name])  # one push for both writings
    (row,) = wake.rows()
    assert (row["stage"], row["reason"], row["level"], row["kind"], row["sender"]) == (
        "written", "", "sole", "name", "codex")
    assert (row["message_id"], row["message_source"], row["target_session_id"]) == (message_id, "channel", cc)
    assert row["reserved_at"] is not None and row["transport_at"] is not None
    ((target, push),) = transports[CC].delivered
    assert target.config_dir.resolve() == wake.config.resolve()  # where its live record is
    assert (push.channel, push.unread, push.from_host, push.from_session, push.source) == (
        "team:wake", 1, WakeSender.CODEX, "", WakeSource.CHANNEL)
    assert (push.mention, push.sender, push.content) == (cc_name, "peer", "hi")
    by_message = await wake.get("/api/channels/wake-deliveries", message_id=message_id)
    by_session = await wake.get("/api/channels/wake-deliveries", session_id=cc)
    assert by_message["total"] == by_session["total"] == 1
    assert by_message["rows"][0]["stage"] == "written" and by_message["rows"][0]["message_source"] == "channel"
    assert (await wake.client.get("/api/channels/wake-deliveries", params={"limit": 201})).status_code == 422


async def test_local_push_offers_reply_to_current_sender_name_only(wake, transports):
    _, cc_name, thread, codex_name = await _pair(wake)
    await wake.declare(thread, codex=True, name="codex-reviewer")
    for sender in ("codex-reviewer", codex_name, "external-reviewer", "agent"):
        await wake.send_as("codex", thread, [cc_name], sender=sender)
    assert [(item.sender, item.reply_to) for _, item in transports[CC].delivered] == [
        ("codex-reviewer", "codex-reviewer"), (codex_name, ""), ("external-reviewer", ""), ("agent", ""),
    ]


async def test_local_api_without_a_host_can_reach_both_hosts(wake, transports):
    cc, cc_name, thread, codex_name = await _pair(wake)
    await wake.send_as("codex", thread, [cc_name, codex_name], headers={}, observe=False)
    assert {(row["target_session_id"], row["stage"], row["sender"]) for row in wake.rows()} == {
        (cc, "written", "unknown"), (thread, "written", "unknown")}
    for host in (CC, CODEX):
        ((_, push),) = transports[host].delivered
        assert push.from_host == WakeSender.UNKNOWN


async def test_a_peer_with_no_sender_host_is_still_refused(wake, transports):
    _, name, _, _ = await _pair(wake)
    stored = await wake.repo.create_channel_message(channel="team:wake", sender="peer", content="x",
                                                    mentions=[name], project_id=wake.project_id)
    wake_on_message(wake.repo, stored, WakeOrigin(source=WakeSource.LAN, sender=WakeSender.UNKNOWN))
    await wake.settled()
    assert wake.outcome(name)[:2] == ("skipped", "unknown_source")
    assert transports[CC].delivered == []


async def test_a_bad_mention_rejects_the_whole_send_before_waking_anyone(wake, transports):
    cc, cc_name, thread, _ = await _pair(wake)
    await wake.declare(cc, name="cc-reviewer")
    response = await wake.send(["cc-reviewer", cc_name, "leader-cc", "never-held"], channel="team:wake")
    assert response.status_code == 400, response.text
    assert [item["reason"] for item in response.json()["rejected"]] == [
        "renamed", "shared_name_retired", "unknown_name",
    ]
    assert await wake.get("/api/channels/team:wake/messages") == []
    await wake.settled()
    assert wake.rows() == [] and transports[CC].delivered == []
    await wake.send_as("codex", thread, ["cc-reviewer"])
    assert wake.delivered_to(CC) == [cc]


async def test_same_host_and_absent_holders_are_skipped(wake):
    cc, cc_name, thread, _ = await _pair(wake)
    gone_name = await wake.cc_session(cc_session("dead"), alive=False)
    await wake.send_as("cc", cc, [cc_name])
    await wake.send_as("codex", thread, [gone_name])
    reasons = [(row["reason"], row["target_session_id"]) for row in wake.rows()]
    assert reasons == [("same_harness", ""), ("no_candidate", "")]


async def test_lan_cannot_wake_by_shared_task_or_old_name(wake, transports):
    cc, cc_name, _, _ = await _pair(wake)
    task = await wake.task()
    await wake.declare(cc, name="cc-reviewer", task_id=task)
    # Inject peer data below the local send validator, as the LAN caller would.
    names = ["leader-cc", f"task-{task[:8]}", cc_name, "cc-reviewer"]
    stored = await wake.repo.create_channel_message(channel="team:wake", sender="peer", content="x",
                                                    mentions=names, project_id=wake.project_id)
    wake_on_message(wake.repo, stored, WakeOrigin(source=WakeSource.LAN, sender=WakeSender.LAN))
    await wake.settled()
    assert [(row["mention"], row["reason"]) for row in wake.rows()] == [
        (name, "no_holder") for name in names[:-1]
    ] + [("cc-reviewer", "")]
    assert wake.delivered_to(CC) == [cc]


async def test_channel_sends_never_record_activity_for_addressing(wake):
    cc, cc_name, _, _ = await _pair(wake)
    await wake.send_as("cc", cc, [])
    assert wake.bindings() == []

    # Reads and acknowledgements still record when the channel was seen.
    await wake.read_as("cc", cc, tool="channel_read_ack", reader=cc_name)
    (binding,) = wake.bindings()
    assert binding["sent_at"] is None and binding["read_at"] is not None

    await wake.send_as("cc", cc, ["task-0badc0de"], status=400)
    await wake.send_as("cc", cc, [])
    assert wake.bindings() == [binding]


async def test_an_acknowledgement_counts_in_the_project_where_the_tool_looked(wake, transports):
    """A session of this project acknowledges another project's channel."""
    cc, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    other = (await wake.repo.create_project(name="other", root_path=str(wake.tmp_path / "other"))).id
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[:2] == ("written", "")
    await wake.read_as("cc", cc, tool="channel_read_ack", reader=cc_name, project_id=other)
    assert [(row["project_id"], row["read_at"] is not None) for row in wake.bindings() if row["session_id"] == cc] == [
        (other, True),
    ]
    assert wake.rows()[0]["read_at"] is None  # clearing over there is no read here
    failed = {"success": False, "error": "HTTP 503: Service Unavailable"}
    await wake._tool("cc", "PostToolUse", cc, "channel_read", {"channel": "team:wake"}, wake.next_call(),
                     answer=failed)
    assert wake.rows()[0]["read_at"] is None
    await wake.read_as("cc", cc)  # channel_read takes no project: a read in every project
    (row,) = wake.rows()
    assert row["stage"] == "written" and row["read_at"] is not None


@pytest.mark.parametrize(("host", "refused", "reads"), [
    ("codex", {"content": [{"type": "text", "text": "Input validation error: 'x' is not valid"}], "isError": True},
     False),
    ("cc", [{"type": "text", "text": "Error: Input validation error"}], False),  # a text that is no API answer
    ("cc", [], True),  # no result reached the hook: nothing known, the completion counts
], ids=["codex-mcp-error", "cc-error-text", "cc-no-result"])
async def test_a_read_the_mcp_layer_refused_reads_nothing(wake, transports, host, refused, reads):
    cc, cc_name, thread, codex_name = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    reader, sender, name = (thread, cc, codex_name) if host == "codex" else (cc, thread, cc_name)
    await wake.send_as("cc" if host == "codex" else "codex", sender, [name])
    call = wake.next_call()
    await wake._tool(host, "PreToolUse", reader, "channel_read", {"channel": "team:wake"}, call)
    observe = wake.cc if host == "cc" else wake.codex
    await observe("PostToolUse", reader, tool_name=(CC_TOOLS if host == "cc" else CODEX_TOOLS) + "channel_read",
                  tool_input={"channel": "team:wake"}, tool_use_id=call, tool_response=refused)
    (row,) = wake.rows()
    assert (row["stage"], row["read_at"] is not None) == ("written", reads)


async def test_a_lan_message_without_project_is_skipped(wake, transports):
    _, cc_name, _, _ = await _pair(wake)
    lan = WakeOrigin(source=WakeSource.LAN, sender=WakeSender.LAN)
    wake_on_message(wake.repo, ChannelMessage(channel="team:wake", sender="peer", content="x",
                                              mentions=[cc_name], project_id=None), lan)
    await wake.settled()
    assert [(row["message_source"], row["reason"]) for row in wake.rows()] == [("peer", "no_project")]

    assert transports[CC].delivered == []


# -- local delivery policy --------------------------------------------------------------


async def test_local_messages_reach_the_same_cc_session_without_a_read(wake, transports):
    _, cc_name, thread, _ = await _pair(wake)
    messages = [await wake.send_as("codex", thread, [cc_name]) for _ in range(5)]
    assert [(row["message_id"], row["stage"]) for row in wake.rows()] == [
        (message_id, "written") for message_id in messages
    ]
    assert len(transports[CC].delivered) == 5


async def test_a_legacy_wait_binding_does_not_block_local_delivery(wake, transports):
    # Given a database with a still-future deadline from the retired wait tool.
    cc, name, thread, _ = await _pair(wake)
    wake.seed_legacy_wait(cc, CC)
    (saved,) = wake.bindings()

    # When a local session mentions the holder on the same channel.
    message_id = await wake.send_as("codex", thread, [name])

    # Then the transport writes the mention and the delivery is visible on a new request.
    deliveries = await wake.get("/api/channels/wake-deliveries", message_id=message_id)
    assert [(row["stage"], row["reason"]) for row in deliveries["rows"]] == [("written", "")]
    assert wake.delivered_to(CC) == [cc]
    await wake.prompt(cc)
    assert wake.outcome(name)[:2] == ("delivered", "")
    assert [row for row in wake.bindings() if row["session_id"] == cc] == [saved]


async def test_local_push_has_no_attempt_budget_or_fanout_cap(wake, transports):
    """Eight mentions of one session on eight channels in a row, each attempt failing: all reach the transport."""
    _, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT, detail="no answer in 15 s")
    for index in range(8):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:burst{index}")
    outcomes = [(row["stage"], row["reason"], row["detail"]) for row in wake.rows()]
    assert outcomes == [("failed", "timeout", "no answer in 15 s")] * 8
    assert len(transports[CC].delivered) == 8

    transports[CC].result = TransportResult(WakeStage.WRITTEN)
    names = [await wake.cc_session(cc_session(f"f{index}0{index}")) for index in range(5)]
    await wake.send_as("codex", thread, names, channel="team:fanout")
    fanout = [(row["mention"], row["stage"]) for row in wake.rows() if row["channel"] == "team:fanout"]
    assert fanout == [(name, "written") for name in names]
    assert len(transports[CC].delivered) == 13


async def test_local_mentions_share_the_pending_codex_reminder_until_it_enters_a_turn(wake, transports):
    cc, _, _, codex_name = await _pair(wake)
    channels = ["team:one", "team:one", "team:two", "team:two", "team:one"]
    for channel in channels:
        await wake.send_as("cc", cc, [codex_name], channel=channel)
    assert [row["stage"] for row in wake.rows()] == ["written"] * len(channels)
    assert [push.channel for _, push in transports[CODEX].delivered] == channels[:1]
    first, *merged = wake.rows()
    assert len(merged) == 4 and all(row["merged_into"] == first["message_id"] for row in merged)


async def test_a_switch_turned_off_after_the_decision_stops_the_transport(wake, transports):
    _, cc_name, thread, _ = await _pair(wake)

    async def switch_off():
        await asyncio.to_thread(switches.store_switches, {CC: False}, utc_now())

    transports[CC].before_deliver = switch_off
    await wake.send_as("codex", thread, [cc_name])
    (row,) = wake.rows()
    assert (row["stage"], row["reason"]) == ("skipped", "switched_off") and row["reserved_at"] is not None
    assert transports[CC].delivered == []


# -- the ledger, health and diagnostics ---------------------------------------------------


async def test_local_read_stamps_the_row_and_a_timely_turn_marks_delivery(wake, monkeypatch, transports):
    cc, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    await wake.send_as("codex", thread, [cc_name], channel="team:read")
    await wake.send_as("codex", thread, [cc_name], channel="team:turn")
    await wake.read_as("cc", cc, "team:read")
    rows = {row["channel"]: row for row in wake.rows()}
    assert rows["team:read"]["stage"] == "written" and rows["team:read"]["read_at"] is not None
    assert rows["team:turn"]["read_at"] is None

    await wake.prompt(cc)
    assert all(row["stage"] == "delivered" and row["turn_at"] is not None for row in wake.rows())
    assert await wake.repo.get_channel_cursor(cc_name, "team:turn", wake.project_id) is not None

    _later(monkeypatch, channel_wake, 31)
    rows = (await wake.get("/api/channels/wake-deliveries", session_id=cc))["rows"]
    assert {row["stage"] for row in rows} == {"delivered"}


async def test_a_late_idle_turn_leaves_the_message_unread(wake, monkeypatch, transports):
    cc, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    await wake.send_as("codex", thread, [cc_name])
    _later(monkeypatch, notices_route, 61 / 60)
    await wake.prompt(cc)
    (row,) = wake.rows()
    assert row["stage"] == "written" and row["turn_at"] is not None
    assert await wake.repo.get_channel_cursor(cc_name, "team:wake", wake.project_id) is None
    _later(monkeypatch, channel_wake, 31)
    _later(monkeypatch, settings_route, 31)
    (shown,) = (await wake.get("/api/channels/wake-deliveries", session_id=cc))["rows"]
    assert shown["stage"] == "written"
    assert (await _status(wake))["claude-code"]["stages_24h"] == {"written": 1}


async def test_five_unanswered_idle_writes_degrade_until_a_timely_turn(wake, monkeypatch, transports):
    """A young write neither ends the degradation nor starts another E38."""
    cc, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    for index in range(5):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:h{index}")
    assert (await _status(wake))["claude-code"]["health"] == "idle"

    async def degraded_keys(minutes: float) -> list[str]:
        findings = await WakePushDetector().detect(_context(wake, cc, utc_now() + timedelta(minutes=minutes)))
        return [finding.key for finding in findings if finding.catalog_id == "wake_push_degraded"]

    _later(monkeypatch, settings_route, 2)
    hosts = await _status(wake)
    assert hosts["claude-code"]["health"] == "degraded"
    assert hosts["claude-code"]["stages_24h"] == {"written": 5}
    run = await degraded_keys(2)
    assert len(run) == 1 and run[0].startswith("wake_push_degraded:claude-code:")

    _later(monkeypatch, entry, 31)  # a sixth push, written 31 minutes later
    await wake.send_as("codex", thread, [cc_name], channel="team:h5")
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    assert await degraded_keys(31) == run
    _later(monkeypatch, settings_route, 62)
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    assert await degraded_keys(62) == run

    _later(monkeypatch, entry, 62)
    _later(monkeypatch, notices_route, 62)
    await wake.send_as("codex", thread, [cc_name], channel="team:h6")
    await wake.prompt(cc)
    assert (await _status(wake))["claude-code"]["health"] == "ok"
    assert await degraded_keys(62) == []


async def test_an_old_busy_delivery_ends_degradation_when_its_turn_is_seen(wake, monkeypatch, transports):
    _, cc_name, thread, _ = await _pair(wake)
    busy = cc_session("1337")
    busy_name = await wake.cc_session(busy)
    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=False)
    await wake.send_as("codex", thread, [busy_name], channel="team:busy")
    _later(monkeypatch, settings_route, 31)
    state = (await _status(wake))["claude-code"]
    assert state["health"] == "idle" and state["stages_24h"] == {"written": 1}

    transports[CC].result = TransportResult(WakeStage.WRITTEN, target_idle=True)
    for index in range(6):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:h{index}")
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    _later(monkeypatch, notices_route, 31)
    await wake.prompt(busy)
    assert wake.outcome(busy_name)[0] == "delivered"
    assert (await _status(wake))["claude-code"]["health"] == "ok"
    findings = await WakePushDetector().detect(_context(wake, busy, utc_now() + timedelta(minutes=31)))
    assert [finding for finding in findings if finding.catalog_id == "wake_push_degraded"] == []


async def test_the_intro_is_said_only_while_a_host_is_live(wake, monkeypatch):
    context = _context(wake, "s", utc_now())
    assert [f.key for f in await WakePushDetector().detect(context)] == ["wake_push_intro:cc"]
    monkeypatch.delitem(registry.TRANSPORTS, CC)
    await switches.start({})
    assert await WakePushDetector().detect(context) == []


@pytest.mark.parametrize("source", ["startup", "resume"])
async def test_the_intro_is_said_when_a_session_starts_or_resumes(wake, source):
    """After an upgrade, `claude --resume` back into a session is a common way in."""
    cc, _, _, _ = await _pair(wake)
    response = await wake.client.post("/api/notices/pending", json={
        "host": "cc", "event": "SessionStart", "source": source, "session_id": cc, "cwd": str(wake.root)})
    assert response.status_code == 200, response.text
    text = response.json()["user_text"]
    assert "点名唤醒已默认开启" in text or "Wake on mention is on" in text, text


async def test_a_row_from_an_unknown_source_reads_as_other(wake):
    with sqlite3.connect(wake.db_path) as connection:
        connection.execute(
            "INSERT INTO channel_wake_deliveries (id, message_id, message_source, project_id, channel, mention,"
            " kind, sender, target_harness, target_session_id, level, stage, reason, decided_at, detail)"
            " VALUES ('r1', 'm1', 'relay', ?, 'team:x', 'x', '', '', '', '', '', 'later_stage', 'new_reason',"
            " '2026-12-11 00:00:00.000000', '')", (wake.project_id,))
    (row,) = (await wake.get("/api/channels/wake-deliveries", message_id="m1"))["rows"]
    assert (row["message_source"], row["stage"], row["reason"]) == ("other", "later_stage", "new_reason")


# -- concurrency ------------------------------------------------------------------------


@pytest.mark.parametrize("senders", [48], ids=["48-at-once"])
async def test_concurrent_local_mentions_each_reach_the_session_once(wake, transports, senders):
    """48 stored mentions of one session start their pushes together.

    The messages are stored first and their pushes started back to back, the way a burst
    of sends lands: through the route one by one, each request's own work would space
    the pushes out and hide a race in the decision.
    """
    _, cc_name, _, _ = await _pair(wake)
    origin = WakeOrigin(source=WakeSource.CHANNEL, sender=WakeSender.CODEX)
    messages = [await wake.repo.create_channel_message(channel="team:wake", sender="peer", content=f"m{index}",
                                                       mentions=[cc_name], project_id=wake.project_id)
                for index in range(senders)]
    for message in messages:
        wake_on_message(wake.repo, message, origin)
    await wake.settled()
    rows = wake.rows()
    assert len(rows) == senders
    assert {row["message_id"] for row in rows if row["stage"] == "written"} == {msg.id for msg in messages}
    assert len(transports[CC].delivered) == senders
