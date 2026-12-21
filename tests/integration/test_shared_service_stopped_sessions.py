"""Many sessions start against a stopped API, and sessions answer the host's handshake
while it stays stopped.

Part of 7.2 "API 应答慢" of docs/shared-local-service-design.md (batch 1, task fe83124f):
the API stops answering (SIGSTOP: it keeps its listening socket, connections still
complete, nothing replies) while clients start. No client starts a second API, moves
the address or stops the silent one; once it continues, every client uses it.

The cases of 7.2 are split by situation over several files, so a run that hands out
whole files runs them side by side: most of their time is spent waiting out the
product's decision windows.
"""

from __future__ import annotations

import os
import signal
import time
from datetime import UTC, datetime

import api_stand_in
import psutil
import pytest
from testlib import release_together

from aiteam.mcp import _autostart
from tests.integration import service_machine
from tests.integration.service_machine import (
    SOURCE,
    StdioMCP,
    autostart_command,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


def test_48_sessions_starting_against_a_slow_api_start_and_stop_nothing(machine, tmp_path):
    """48 MCP session startups at once, each with its own TMPDIR (so no startup lock
    is shared), half of them with a ledger naming the stopped API. None starts an API,
    none signals the stopped one, the address stays."""
    api = machine.start_api()
    machine.register(machine.port)
    stand_in = api_stand_in.write(tmp_path / "stand-in")  # what a wrongly started API would run
    gate = tmp_path / "gate"
    commands = []
    for index in range(48):
        command = autostart_command(machine, tmp_path / f"tmp-{index}", gate)
        if index % 2:
            (tmp_path / f"tmp-{index}" / "aiteam-api.pid").write_text(str(api.pid))
        commands.append(command)
    stop_process(api.pid)
    env = machine.env("tmp-drivers", pythonpath=f"{stand_in}{os.pathsep}{SOURCE}")
    env["FAKE_API_VERSION"] = "0.0.0"
    codes = release_together(commands, gate, env)
    assert codes == [0] * 48

    assert machine.api_processes() == {api.pid}
    assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED
    assert machine.port_file() == str(machine.port)
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    reported = wait_until(
        lambda: (found := machine.events("api.autostart.skipped", reason="api_not_answering")) and
        len(found) == 48 and found, 10, "48 reports in the journals")
    assert {event["target_pid"] for event in reported} == {api.pid}
    os.kill(api.pid, signal.SIGCONT)
    assert api_stand_in.health(machine.port, timeout=10)["status"] == "ok"


# Claude Code gives an MCP server about 30 seconds to answer the handshake; past it the
# session starts without the server and the user has to reconnect it by hand.
HOST_STARTUP_LIMIT_S = 30


def test_sessions_answer_the_handshake_while_the_api_is_stopped(machine, monkeypatch):
    """Review of batch 1 (P1-1, and P1-a of its recheck): with the product's wait, the
    session's startup queries no longer wait out their own timeouts after the
    autostart reported a silent API.

    Two stdio sessions share one TMPDIR, so one of them waits on the other's startup
    lock. Each answers the MCP handshake inside the host's startup limit while the API
    stays stopped; a tool call meanwhile answers the report and starts nothing. Once
    the API continues, the same sessions use it without a reconnect (design 7.2: once
    it recovers, every client works): calls that name no project resolve the
    directory's one, and the messages they send are stored with it.
    """
    api = machine.start_api()
    machine.register(machine.port)
    project = machine.register_project("slow-api")
    stop_process(api.pid)
    monkeypatch.setattr(service_machine, "WAIT_SECONDS", _autostart._UNANSWERED_API_WAIT_SECONDS)
    (machine.root / "tmp-mcp").mkdir()
    (machine.root / "tmp-mcp-too").symlink_to(machine.root / "tmp-mcp")  # the same TMPDIR
    started = time.monotonic()
    sessions = [StdioMCP(machine, "tmp-mcp"), StdioMCP(machine, "tmp-mcp-too")]
    try:
        handshakes = []
        for session in sessions:
            session.initialize()
            handshakes.append(round(time.monotonic() - started, 1))
        print(f"handshake answered after {handshakes} s (host limit {HOST_STARTUP_LIMIT_S} s)")
        assert max(handshakes) < HOST_STARTUP_LIMIT_S, handshakes
        for session in sessions:
            held = session.answer("channel_send", {"channel": "team:handshake", "message": "while stopped"})
            assert "没有另起服务" in held.get("tool_error", ""), held
            assert "aiteam service restart" in held.get("tool_error", ""), held
        assert machine.api_processes() == {api.pid}
        assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED

        continued = datetime.now(UTC)
        os.kill(api.pid, signal.SIGCONT)
        for index, session in enumerate(sessions):
            listed = session.call_tool("task_list_project", {})
            assert "wall" in listed, listed
            sent = session.call_tool("channel_send", {"channel": "team:handshake", "message": f"session {index}"})
            assert sent.get("success", True) is not False, sent
    finally:
        for session in sessions:
            session.close()

    # Read back from the database file, and from the journals the processes wrote.
    assert machine.stored_messages("team:handshake") == [("session 0", project), ("session 1", project)]
    assert machine.api_processes() == {api.pid}
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    assert len(machine.events("api.startup.begin")) == 1
    project_queries = wait_until(
        lambda: (found := [event for event in machine.events("http.client.started")
                           if event["url"].endswith("/api/projects")]) and len(found) == 2 and found,
        10, "both sessions' project queries in the journals")
    assert all(datetime.fromisoformat(event["timestamp"]) >= continued for event in project_queries)
