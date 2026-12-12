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
from aiteam.api.wake_push.entry import SOURCE_CHECKS, WakeOrigin, wake_on_message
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
    await wake.start_wait("codex", thread)
    await wake.prompt(cc)
    await wake.settled()
    assert wake.rows() == [] and wake.bindings() == [] and addressed == []


async def test_one_switch_off_leaves_that_side_out(wake, transports):
    cc, cc_name, thread, codex_name = await _pair(wake)
    await wake.client.put("/api/settings/wake-push", json={"cc_enabled": False})
    await wake.send_as("codex", thread, [cc_name])
    await wake.send_as("cc", cc, [codex_name])
    assert [(row["mention"], row["stage"]) for row in wake.rows()] == [(codex_name, "written")]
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
    by_message = await wake.get("/api/channels/wake-deliveries", message_id=message_id)
    by_session = await wake.get("/api/channels/wake-deliveries", session_id=cc)
    assert by_message["total"] == by_session["total"] == 1
    assert by_message["rows"][0]["stage"] == "written" and by_message["rows"][0]["message_source"] == "channel"
    assert (await wake.client.get("/api/channels/wake-deliveries", params={"limit": 201})).status_code == 422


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


async def test_why_a_mention_wakes_nobody(wake):
    cc, cc_name, thread, codex_name = await _pair(wake)
    gone = cc_session("dead")
    gone_name = await wake.cc_session(gone, alive=False)
    await wake.send_as("cc", cc, [codex_name.replace("codex", "cc")])  # nobody holds it
    await wake.send_as("cc", cc, [cc_name])  # its own host
    await wake.send_as("codex", thread, [gone_name])  # its holder is gone
    reasons = [(row["reason"], row["target_session_id"]) for row in wake.rows()]
    assert reasons == [("no_holder", ""), ("same_harness", ""), ("no_candidate", "")]


async def test_a_shared_name_is_told_apart_by_the_conversation(wake):
    first, second, third = cc_session("aa01"), cc_session("bb02"), cc_session("cc03")
    for session in (first, second, third):
        await wake.cc_session(session)
    await wake.declare(third, name="third-reviewer")  # declared: no longer a holder of leader-cc
    thread = codex_thread("aaaa")
    await wake.codex_session(thread)

    await wake.send_as("codex", thread, ["leader-cc"])
    assert wake.outcome("leader-cc")[:2] == ("skipped", "ambiguous")

    await wake.send_as("cc", first, [], channel="team:elsewhere")  # sent in the project lately
    await wake.send_as("codex", thread, ["leader-cc"])
    row = wake.rows()[-1]
    assert (row["level"], row["target_session_id"]) == ("project", first)

    await wake.send_as("cc", second, [])  # the latest on this channel
    await wake.send_as("codex", thread, ["leader-cc"])
    row = wake.rows()[-1]
    assert (row["level"], row["target_session_id"]) == ("channel", second)

    await wake.send_as("cc", third, [])  # the latest now, and not a candidate: no earlier one stands in
    await wake.send_as("codex", thread, ["leader-cc"])
    assert wake.outcome("leader-cc")[:2] == ("skipped", "ambiguous")


async def test_only_a_stored_send_takes_the_conversation_over(wake):
    cc, _, _, _ = await _pair(wake)
    call = wake.next_call()
    arguments = {"channel": "team:wake", "message": "hi", "sender": "peer"}
    await wake._tool("cc", "PreToolUse", cc, "channel_send", arguments, call)
    await wake._tool("cc", "PostToolUse", cc, "channel_send", arguments, call)  # no answer: nothing stored
    await wake.read_as("cc", cc)
    await wake.read_as("cc", cc, tool="channel_read_ack", reader="leader-cc")
    await wake.start_wait("cc", cc)
    assert [row["sent_at"] for row in wake.bindings()] == [None]
    await wake.send_as("cc", cc, [])
    (binding,) = wake.bindings()
    assert binding["sent_at"] is not None


async def test_a_refused_send_takes_nothing_over_from_the_one_before_it(wake):
    """Two sessions send as "agent" on one channel; the second send is refused: only the first took over."""
    first, second = cc_session("aa01"), cc_session("bb02")
    for session in (first, second):
        await wake.cc_session(session)
    await wake.send_as("cc", first, [], sender="agent")
    await wake.send_as("cc", second, ["task-0badc0de"], sender="agent", status=400)  # no such task
    sent = {row["session_id"]: row["sent_at"] for row in wake.bindings()}
    assert sent[first] is not None and sent.get(second) is None


async def test_a_wait_and_an_acknowledgement_count_where_the_tool_looked(wake):
    """A session of this project waiting on, then clearing, another project's channel."""
    cc, cc_name, thread, _ = await _pair(wake)
    other = (await wake.repo.create_project(name="other", root_path=str(wake.tmp_path / "other"))).id
    await wake.start_wait("cc", cc, project_id=other)
    assert [(row["project_id"], row["wait_until"] is not None) for row in wake.bindings()] == [(other, True)]
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[:2] == ("written", "")  # a wait over there holds nothing here
    await wake.read_as("cc", cc, tool="channel_read_ack", reader=cc_name, project_id=other)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[1] == "awaiting_read"  # clearing over there is no read here
    failed = {"success": False, "error": "HTTP 503: Service Unavailable"}
    await wake._tool("cc", "PostToolUse", cc, "channel_read", {"channel": "team:wake"}, wake.next_call(),
                     answer=failed)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[1] == "awaiting_read"  # a failed read reads nothing
    await wake.read_as("cc", cc)  # channel_read takes no project: a read in every project
    await wake.send_as("codex", thread, [cc_name])
    assert [row["stage"] for row in wake.rows()] == ["read_confirmed", "skipped", "skipped", "written"]


@pytest.mark.parametrize(("host", "refused", "reads"), [
    ("codex", {"content": [{"type": "text", "text": "Input validation error: 'x' is not valid"}], "isError": True},
     False),
    ("cc", [{"type": "text", "text": "Error: Input validation error"}], False),  # a text that is no API answer
    ("cc", [], True),  # no result reached the hook: nothing known, the completion counts
], ids=["codex-mcp-error", "cc-error-text", "cc-no-result"])
async def test_a_read_the_mcp_layer_refused_reads_nothing(wake, host, refused, reads):
    cc, cc_name, thread, codex_name = await _pair(wake)
    reader, sender, name = (thread, cc, codex_name) if host == "codex" else (cc, thread, cc_name)
    await wake.send_as("cc" if host == "codex" else "codex", sender, [name])
    call = wake.next_call()
    await wake._tool(host, "PreToolUse", reader, "channel_read", {"channel": "team:wake"}, call)
    observe = wake.cc if host == "cc" else wake.codex
    await observe("PostToolUse", reader, tool_name=(CC_TOOLS if host == "cc" else CODEX_TOOLS) + "channel_read",
                  tool_input={"channel": "team:wake"}, tool_use_id=call, tool_response=refused)
    assert [row["stage"] for row in wake.rows()] == ["read_confirmed" if reads else "written"]


async def test_a_message_without_project_and_a_source_check(wake, transports):
    """The LAN caller's interface: its own origin, the peer table, and its check before the transport."""
    cc, cc_name, _, _ = await _pair(wake)
    lan = WakeOrigin(source=WakeSource.LAN, sender=WakeSender.LAN)
    wake_on_message(wake.repo, ChannelMessage(channel="team:wake", sender="peer", content="x",
                                              mentions=[cc_name], project_id=None), lan)
    await wake.settled()
    assert [(row["message_source"], row["reason"]) for row in wake.rows()] == [("peer", "no_project")]

    async def revoked(target, push):
        return "peer_revoked"

    SOURCE_CHECKS[WakeSource.LAN] = revoked
    try:
        stored = await wake.repo.create_channel_message(channel="team:wake", sender="peer", content="x",
                                                        mentions=[cc_name], project_id=wake.project_id)
        wake_on_message(wake.repo, stored, lan)
        await wake.settled()
    finally:
        SOURCE_CHECKS.pop(WakeSource.LAN)
    assert wake.rows()[-1]["stage"] == "skipped" and wake.rows()[-1]["reason"] == "peer_revoked"
    assert transports[CC].delivered == []


# -- merging and the fan-out cap ---------------------------------------------------------


async def test_pushed_and_unread_waits_for_a_read_or_thirty_minutes(wake, monkeypatch):
    cc, cc_name, thread, _ = await _pair(wake)
    await wake.send_as("codex", thread, [cc_name])
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[:2] == ("skipped", "awaiting_read")
    await wake.read_as("cc", cc)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[0] == "written"
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[1] == "awaiting_read"
    _later(monkeypatch, entry, 31)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[0] == "written"


async def test_a_wait_in_flight_holds_pushes_until_it_ends(wake, monkeypatch):
    cc, cc_name, thread, _ = await _pair(wake)
    await wake.start_wait("cc", cc, timeout_seconds=45, io_timeout_seconds=10)
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[1] == "wait_in_flight"
    await wake.touch(cc)  # any later event of the session ends it
    assert [row["wait_until"] for row in wake.bindings() if row["session_id"] == cc] == [None]
    await wake.send_as("codex", thread, [cc_name])
    assert wake.outcome(cc_name)[0] == "written"

    started = utc_now()
    await wake.start_wait("cc", cc, timeout_seconds="soon")  # unreadable: the fallback window
    (until,) = [row["wait_until"] for row in wake.bindings() if row["session_id"] == cc]
    assert until is not None and str(started + timedelta(minutes=9)) < until < str(started + timedelta(minutes=11))


async def test_a_session_has_no_attempt_budget_and_a_message_reaches_four(wake, transports):
    """Eight mentions of one session on eight channels in a row, each attempt failing: all reach the transport."""
    cc, cc_name, thread, _ = await _pair(wake)
    transports[CC].result = TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT, detail="no answer in 15 s")
    for index in range(8):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:burst{index}")
    outcomes = [(row["stage"], row["reason"], row["detail"]) for row in wake.rows()]
    assert outcomes == [("failed", "timeout", "no answer in 15 s")] * 8
    assert len(transports[CC].delivered) == 8

    transports[CC].result = TransportResult(WakeStage.WRITTEN)
    names = [await wake.cc_session(cc_session(f"f{index}0{index}")) for index in range(5)]
    await wake.send_as("codex", thread, names, channel="team:fanout")
    fanout = [row["reason"] for row in wake.rows() if row["channel"] == "team:fanout"]
    assert sorted(fanout) == ["", "", "", "", "fanout_cap"]


async def test_a_codex_thread_has_one_push_in_flight_until_it_turns(wake, transports):
    cc, _, thread, codex_name = await _pair(wake)
    await wake.send_as("cc", cc, [codex_name], channel="team:one")
    await wake.send_as("cc", cc, [codex_name], channel="team:one")  # judged before awaiting_read
    await wake.send_as("cc", cc, [codex_name], channel="team:two")
    assert [row["reason"] for row in wake.rows()] == ["", "thread_pending", "thread_pending"]
    await wake.prompt(thread, host="codex")
    first = wake.rows()[0]
    assert first["stage"] == "observed_turn" and first["turn_at"] is not None
    await wake.send_as("cc", cc, [codex_name], channel="team:three")
    assert wake.outcome(codex_name)[0] == "written"
    assert transports[CODEX].delivered[0][1].from_session == cc  # the display number's source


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


async def test_reads_and_turns_complete_the_rows_and_unknown_is_computed(wake, monkeypatch):
    cc, cc_name, thread, _ = await _pair(wake)
    await wake.send_as("codex", thread, [cc_name], channel="team:read")
    await wake.send_as("codex", thread, [cc_name], channel="team:turn")
    await wake.send_as("codex", thread, [cc_name], channel="team:quiet")
    await wake.read_as("cc", cc, "team:read")
    stages = {row["channel"]: row["stage"] for row in wake.rows()}
    assert stages["team:read"] == "read_confirmed"
    await wake.prompt(cc)
    stages = {row["channel"]: (row["stage"], row["turn_at"] is not None) for row in wake.rows()}
    assert stages["team:turn"] == ("observed_turn", True) and stages["team:quiet"] == ("observed_turn", True)
    assert stages["team:read"] == ("read_confirmed", True)

    _later(monkeypatch, channel_wake, 31)
    rows = (await wake.get("/api/channels/wake-deliveries", session_id=cc))["rows"]
    assert {row["stage"] for row in rows} == {"read_confirmed", "observed_turn"}


async def test_a_late_turn_is_news_and_not_unknown(wake, monkeypatch):
    """A turn two minutes after the write (a long turn, a held message let through) is no observed_turn,
    but it is evidence: the row does not read as unknown, nor count toward degraded."""
    cc, cc_name, thread, _ = await _pair(wake)
    await wake.send_as("codex", thread, [cc_name])
    _later(monkeypatch, notices_route, 2)
    await wake.prompt(cc)
    (row,) = wake.rows()
    assert row["stage"] == "written" and row["turn_at"] is not None
    _later(monkeypatch, channel_wake, 31)
    _later(monkeypatch, settings_route, 31)
    (shown,) = (await wake.get("/api/channels/wake-deliveries", session_id=cc))["rows"]
    assert shown["stage"] == "written"
    assert (await _status(wake))["claude-code"]["stages_24h"] == {"written": 1}


async def test_five_unanswered_writes_degrade_a_host_until_a_push_shows_an_effect(wake, monkeypatch):
    """A young write after them neither ends the degradation nor starts another: one E38 for it."""
    cc, cc_name, thread, _ = await _pair(wake)
    for index in range(5):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:h{index}")
    assert (await _status(wake))["claude-code"]["health"] == "idle"

    async def degraded_keys(minutes: float) -> list[str]:
        findings = await WakePushDetector().detect(_context(wake, cc, utc_now() + timedelta(minutes=minutes)))
        return [finding.key for finding in findings if finding.catalog_id == "wake_push_degraded"]

    _later(monkeypatch, settings_route, 31)
    hosts = await _status(wake)
    assert hosts["claude-code"]["health"] == "degraded" and hosts["claude-code"]["stages_24h"] == {"unknown": 5}
    run = await degraded_keys(31)
    assert len(run) == 1 and run[0].startswith("wake_push_degraded:claude-code:")

    _later(monkeypatch, entry, 31)  # a sixth push, written 31 minutes later
    await wake.send_as("codex", thread, [cc_name], channel="team:h5")
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    assert await degraded_keys(31) == run
    _later(monkeypatch, settings_route, 62)
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    assert await degraded_keys(62) == run

    await wake.read_as("cc", cc, "team:h4")  # the newest of the run is read: an effect
    _later(monkeypatch, settings_route, 31)
    assert (await _status(wake))["claude-code"]["health"] == "ok"
    assert await degraded_keys(31) == []


async def test_an_effect_ends_the_degradation_of_every_push_written_before_it(wake, monkeypatch):
    """The oldest of six unanswered pushes is read at last: the effect is seen now, so the five
    written after that push, but before the read, no longer count."""
    cc, cc_name, thread, _ = await _pair(wake)
    for index in range(6):
        await wake.send_as("codex", thread, [cc_name], channel=f"team:h{index}")
    _later(monkeypatch, settings_route, 31)
    assert (await _status(wake))["claude-code"]["health"] == "degraded"
    await wake.read_as("cc", cc, "team:h0")
    assert (await _status(wake))["claude-code"]["health"] == "ok"
    findings = await WakePushDetector().detect(_context(wake, cc, utc_now() + timedelta(minutes=31)))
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
async def test_concurrent_mentions_attempt_a_session_once(wake, senders):
    """48 stored mentions of one session start their pushes together: exactly one is attempted.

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
    stages = [row["stage"] for row in wake.rows()]
    assert len(stages) == senders and stages.count("written") == 1
    assert stages.count("skipped") == senders - 1
