"""7.2 "API 应答慢" of docs/shared-local-service-design.md (batch 1, task fe83124f).

The API stops answering (SIGSTOP: it keeps its listening socket, connections still
complete, nothing replies) while clients start. No client starts a second API, moves
the address or stops the silent one; once it continues, every client uses it.

The CLI also waits on the held service, and explicit recovery exercises its separate
identity checks before sending a signal.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime

import api_stand_in
import psutil
import pytest
from testlib import release_together

from aiteam.mcp import _autostart
from tests.integration import service_machine
from tests.integration.service_machine import (
    SOURCE,
    WAIT_SECONDS,
    StdioMCP,
    autostart,
    autostart_command,
    channel_messages,
    codex_helper,
    http,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")

# Claude Code gives an MCP server about 30 seconds to answer the handshake; past it the
# session starts without the server and the user has to reconnect it by hand.
HOST_STARTUP_LIMIT_S = 30


_DELAYED_HEALTH_API = """
import asyncio
import sys
from pathlib import Path

import uvicorn
from aiteam.api.app import create_app

port, delay_flag, delay = sys.argv[1:]
app = create_app()


@app.middleware("http")
async def delay_health(request, call_next):
    if request.url.path == "/api/health" and Path(delay_flag).exists():
        await asyncio.sleep(float(delay))
    return await call_next(request)


uvicorn.run(app, host="127.0.0.1", port=int(port))
"""


def _start_api_with_slow_health(machine, delay=1.5):
    delay_flag = machine.root / "delay-health"
    with (machine.root / "api-stderr.log").open("ab") as output:
        api = subprocess.Popen(
            [sys.executable, "-c", _DELAYED_HEALTH_API, str(machine.port), str(delay_flag), str(delay)],
            cwd=machine.root, env=machine.env("tmp-api"), stdin=subprocess.DEVNULL,
            stdout=output, stderr=output,
        )
    machine.wait_answering(api)
    delay_flag.touch()
    return api


def _assert_original_api_served_message(machine, api, message):
    assert channel_messages(machine.port, "team:slow-health") == [message]
    assert machine.listeners() == {api.pid}
    assert machine.port_file() == str(machine.port)
    assert not machine.events("api.autostart.spawn_attempt")
    assert not machine.events("api.termination.requested")


@pytest.mark.parametrize("delay", [1.5, 4.0], ids=["1.5-seconds", "4-seconds"])
def test_stdio_start_reuses_service_when_health_answers_within_the_budget(machine, delay):
    api = _start_api_with_slow_health(machine, delay)
    mcp = StdioMCP(machine, "tmp-mcp", wait=15)
    try:
        mcp.initialize()
        assert not machine.events("api.autostart.skipped"), machine.debug_log()
        reuse = wait_until(lambda: machine.events("api.autostart.reused", target_pid=api.pid),
                           5, "stdio startup to reuse the API")
        began, = machine.events("api.autostart.begin")
        elapsed = datetime.fromisoformat(reuse[0]["timestamp"]) - datetime.fromisoformat(began["timestamp"])
        assert elapsed.total_seconds() < 15, elapsed
        sent = mcp.answer("channel_send", {"channel": "team:slow-health", "message": "reused",
                                          "sender": "mcp", "project_id": "slow-health"})
        assert sent.get("success") is True, sent
    finally:
        mcp.close()

    _assert_original_api_served_message(machine, api, "reused")


def test_held_stdio_session_reuses_service_when_health_resumes_slowly(machine):
    api = _start_api_with_slow_health(machine)
    stop_process(api.pid)
    mcp = StdioMCP(machine, "tmp-mcp", wait=0.25)
    try:
        mcp.initialize()
        assert machine.events("api.autostart.skipped", reason="api_not_answering", target_pid=api.pid)
        assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED
        os.kill(api.pid, signal.SIGCONT)
        sent = mcp.answer("channel_send", {"channel": "team:slow-health", "message": "resumed",
                                          "sender": "mcp", "project_id": "slow-health"})
        assert sent.get("success") is True, sent
    finally:
        mcp.close()

    _assert_original_api_served_message(machine, api, "resumed")


@pytest.mark.parametrize("ledger", ["other_tmpdir", "recorded_pid"])
def test_slow_api_is_not_duplicated_or_stopped_by_starting_clients(machine, ledger):
    """A stdio MCP session, Codex helper and CLI start while the API is stopped.

    other_tmpdir is the 2026-12-08 case: whoever started the API wrote its PID into
    another TMPDIR, and the session took the silent port for another program's.
    recorded_pid is reduction 2: the session's ledger names the API and it stays silent.
    """
    api = machine.start_api()
    machine.register(machine.port)
    if ledger == "recorded_pid":
        (machine.root / "tmp-mcp").mkdir()
        (machine.root / "tmp-mcp" / "aiteam-api.pid").write_text(str(api.pid))
    stop_process(api.pid)

    mcp = StdioMCP(machine, "tmp-mcp")
    try:
        reports = wait_until(lambda: machine.events("api.autostart.skipped", reason="api_not_answering"),
                             30, "the MCP autostart to decide")
        assert reports[0]["target_pid"] == api.pid
        helper = codex_helper(machine)
        assert helper.returncode != 0 and "aiteam service restart" in helper.stderr, helper.stderr
        cli = machine.cli("service", "start", "--json")
        assert cli.returncode != 0 and cli.stdout.strip(), (cli.returncode, cli.stderr, cli.stdout)
        stalled = json.loads(cli.stdout)
        assert stalled["reason"] == "api_not_answering" and stalled["pid"] == api.pid, stalled
        # Still stopped: one API, the same address, nothing signalled.
        assert machine.api_processes() == machine.listeners() == {api.pid}
        assert machine.port_file() == str(machine.port)
        assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED

        os.kill(api.pid, signal.SIGCONT)
        mcp.initialize()
        sent = mcp.call_tool("channel_send", {"channel": "team:slow-api", "message": "after the stop",
                                              "sender": "mcp", "project_id": "slow-api"})
        assert sent.get("success", True) is not False, sent
        resumed = codex_helper(machine)
        assert resumed.returncode == 0, resumed.stderr
        cli = machine.cli("service", "start", "--json")
        assert cli.returncode == 0 and cli.stdout.strip(), (cli.returncode, cli.stderr, cli.stdout)
        assert json.loads(cli.stdout)["pid"] == api.pid, cli.stdout
    finally:
        mcp.close()

    # Read back through another request, and from the journals the processes wrote.
    assert "after the stop" in channel_messages(machine.port, "team:slow-api")
    assert machine.api_processes() == {api.pid}
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    assert len(machine.events("api.startup.begin")) == 1
    wait_until(lambda: machine.events("api.autostart.skipped", reason="api_not_answering"), 10, "the MCP journal")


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


# The API's slots for requests that use the database (aiteam.api.middleware), less the
# one it reserves for hooks; a request past them queues for up to 30 seconds, then 503.
_DB_SLOTS = 4


@contextmanager
def _database_congested(port: int):
    """Every database slot of the API at *port* held by a write whose body never comes
    (the slot is taken before the body is read), until the block ends. A request that
    needs the database meanwhile waits out its queue; the health check does not queue."""
    stalled = []
    try:
        for _ in range(_DB_SLOTS):
            connection = socket.create_connection(("127.0.0.1", port), timeout=10)
            connection.sendall(f"POST /api/channels/team:stalled/messages HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                               "Content-Type: application/json\r\nContent-Length: 64\r\n\r\n{".encode())
            stalled.append(connection)
        wait_until(lambda: not _answers_in_time(port, "/api/teams", 1.0), 30, "every database slot to be taken")
        assert _answers_in_time(port, "/api/health", 5.0)
        yield
    finally:
        for connection in stalled:
            connection.close()


def _answers_in_time(port: int, path: str, timeout: float) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            response.read()
    except OSError:
        return False
    return True


def test_project_query_that_fails_under_congestion_is_retried_by_the_same_session(machine):
    """Recheck of batch 1 (P1-b), its reproduction: the session starts while the API is
    stopped; when it continues, the health check answers but the database is
    congested, so the project query the release runs times out. The session stays
    held instead of going on without its project; once the congestion clears, the
    same session's calls that name no project resolve the directory's one."""
    api = machine.start_api()
    machine.register(machine.port)
    project = machine.register_project("slow-api")
    stop_process(api.pid)
    session = StdioMCP(machine, "tmp-mcp")
    try:
        session.initialize()
        os.kill(api.pid, signal.SIGCONT)
        machine.wait_answering(api)
        with _database_congested(machine.port):
            congested = session.call_tool("team_list", {})
            assert congested.get("success") is False and "查询本会话所属项目没有成功" in congested["error"], congested
        listed = session.call_tool("task_list_project", {})
        assert "wall" in listed, listed
        sent = session.call_tool("channel_send", {"channel": "team:congested", "message": "after the congestion"})
        assert sent.get("success", True) is not False, sent
    finally:
        session.close()

    assert machine.stored_messages("team:congested") == [("after the congestion", project)]
    assert machine.events("api.autostart.skipped", reason="api_not_answering")
    assert len(machine.events("mcp.api_requests.released")) == 1
    assert machine.api_processes() == {api.pid}


# Another protocol's server (as a mail server does, it greets first and never speaks
# HTTP); writes down the first line of what it was sent.
_OTHER_PROTOCOL = (
    "import socket, sys, threading\n"
    "log = open(sys.argv[2], 'a', buffering=1)\n"
    "def serve(connection):\n"
    "    with connection:\n"
    "        connection.sendall(b'220 mail.example ESMTP ready\\r\\n')\n"
    "        connection.settimeout(10)\n"
    "        try:\n"
    "            sent = connection.recv(65536)\n"
    "        except OSError:\n"
    "            return\n"
    "        if sent:  # a port probe connects and sends nothing\n"
    "            log.write(sent.split(b'\\r\\n', 1)[0].decode() + '\\n')\n"
    "listener = socket.create_server(('127.0.0.1', int(sys.argv[1])))\n"
    "while True:\n"
    "    threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()\n"
)


@pytest.mark.skipif("aiteam" in sys.executable.lower(), reason="an interpreter path naming the OS is not unrelated")
def test_program_speaking_another_protocol_on_the_registered_port_gets_the_occupied_report(machine):
    """Recheck of batch 1 (P2 and P1-c): the registered port is held by a server of
    another protocol, whose greeting is no HTTP answer. A tool call answers the
    report on the occupied port (not that program's greeting as an MCP error), and the
    health check's hint gives the same advice rather than a restart of the API."""
    log = machine.root / "other-protocol.log"
    log.touch()
    other = subprocess.Popen([sys.executable, "-c", _OTHER_PROTOCOL, str(machine.port), str(log)],
                             cwd=machine.root, env=machine.env("tmp-other"), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    wait_until(lambda: _listening(machine.port) or other.poll() is not None, 60, "the other program to listen")
    machine.register(machine.port)
    mcp = StdioMCP(machine, "tmp-mcp")
    try:
        mcp.initialize()
        held = mcp.answer("channel_send", {"channel": "team:other-protocol", "message": "while held"})
        assert str(machine.port) in held.get("tool_error", "") and "占用" in held["tool_error"], held
        # A tool that reads the session's project first answers the same report.
        assert mcp.answer("task_list_project", {}) == held
        health = mcp.call_tool("os_health_check", {})
        assert health is not None and health["status"] == "unhealthy", health
        assert health["hint"] == held["tool_error"] and "os_restart_api" not in health["hint"], health
    finally:
        mcp.close()

    assert machine.events("api.autostart.skipped", reason="port_held_by_other_program")
    assert machine.events("api.autostart.spawn_attempt") == []
    # Only health checks reached it: no business request, no project query.
    assert set(log.read_text().splitlines()) == {"GET /api/health HTTP/1.1"}


# Another program's HTTP server: answers 404 to everything and writes down what it was asked.
_OTHER_PROGRAM = (
    "import http.server, sys\n"
    "log = open(sys.argv[2], 'a', buffering=1)\n"
    "class Handler(http.server.BaseHTTPRequestHandler):\n"
    "    def answer(self):\n"
    "        self.rfile.read(int(self.headers.get('Content-Length') or 0))\n"
    "        log.write(self.command + ' ' + self.path + '\\n')\n"
    "        self.send_response(404)\n"
    "        self.send_header('Content-Length', '0')\n"
    "        self.end_headers()\n"
    "    do_GET = do_POST = do_PUT = do_DELETE = answer\n"
    "    def log_message(self, *args):\n"
    "        pass\n"
    "http.server.ThreadingHTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()\n"
)


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


@pytest.mark.skipif("aiteam" in sys.executable.lower(), reason="an interpreter path naming the OS is not unrelated")
def test_other_program_on_the_registered_port_gets_no_requests_until_the_api_is_back(machine):
    """Review of batch 1 (P1-6): the registered port is held by another program. The
    session reports it and sends that program nothing but health checks: no project
    query, no always-load list or its report, no tool's request. Once the program ends
    and the API is back at the address, the same session uses it."""
    log = machine.root / "other-program.log"
    log.touch()
    other = subprocess.Popen([sys.executable, "-c", _OTHER_PROGRAM, str(machine.port), str(log)],
                             cwd=machine.root, env=machine.env("tmp-other"), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    wait_until(lambda: _listening(machine.port) or other.poll() is not None, 60, "the other program to listen")
    machine.register(machine.port)
    mcp = StdioMCP(machine, "tmp-mcp")
    try:
        mcp.initialize()
        held = mcp.call_tool("channel_send", {"channel": "team:other-program", "message": "while held",
                                              "sender": "mcp", "project_id": "slow-api"})
        assert held.get("success") is False, held
        assert str(machine.port) in held["error"] and "占用" in held["error"], held
        health = mcp.call_tool("os_health_check", {})
        assert health["hint"] == held["error"] and "os_restart_api" not in health["hint"], health
        assert set(log.read_text().splitlines()) == {"GET /api/health"}

        # Recovered the way the report says: the program ends, and the API starts at the address.
        other.kill()
        other.wait(timeout=10)
        api = machine.start_api()
        sent = mcp.call_tool("channel_send", {"channel": "team:other-program", "message": "after it ended",
                                              "sender": "mcp", "project_id": "slow-api"})
        assert sent.get("success", True) is not False, sent
    finally:
        mcp.close()

    assert channel_messages(machine.port, "team:other-program") == ["after it ended"]
    assert set(log.read_text().splitlines()) == {"GET /api/health"}
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.autostart.skipped", reason="port_held_by_other_program")
    assert machine.api_processes() == {api.pid}


def test_silent_api_started_by_aiteam_up_is_waited_for_never_duplicated(machine):
    """Review of batch 1 (P1-2), its reproduction: the API runs as ``python3 -m aiteam up``
    (a launch form the repository supports), the database never registered an address,
    and it stops answering while a session starts. The session waits for it and reports
    it; it never takes it for another program and starts a second API elsewhere."""
    with (machine.root / "aiteam-up.log").open("ab") as output:
        up = subprocess.Popen(
            [sys.executable, "-m", "aiteam", "up", "--api-port", str(machine.port), "--no-dashboard"],
            cwd=machine.root, env=machine.env("tmp-up"), stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            start_new_session=True)
    machine.wait_answering(up)
    stop_process(up.pid)

    result = autostart(machine, "tmp-mcp", wait=WAIT_SECONDS)
    assert result.returncode == 0, result.stderr
    reported = wait_until(lambda: machine.events("api.autostart.skipped", reason="api_not_answering"), 10,
                          "the session's report in its journal")
    assert [event["target_pid"] for event in reported] == [up.pid]
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    assert machine.port_file() == str(machine.port)
    assert psutil.Process(up.pid).status() == psutil.STATUS_STOPPED
    assert len(machine.events("api.startup.begin")) == 1


@pytest.mark.parametrize("record", ["missing", "stale-address"])
def test_service_lock_prevents_startup_before_a_usable_address_is_published(machine, record):
    api = machine.start_api()
    stop_process(api.pid)
    if record == "missing":
        machine.service_record.unlink()
        (machine.data / "api_port.txt").unlink(missing_ok=True)
    else:
        refused_port = api_stand_in.free_port()
        assert refused_port not in (8000, machine.port) and not machine.listeners(refused_port)
        state = json.loads(machine.service_record.read_bytes())
        state[machine.database.name].update(port=refused_port, url=f"http://127.0.0.1:{refused_port}")
        machine.service_record.write_text(json.dumps(state), encoding="utf-8")
        machine.register(refused_port)
    previous = machine.port_file()
    result = autostart(machine, "tmp-mcp", wait=WAIT_SECONDS)
    assert result.returncode == 0, result.stderr
    assert machine.events("api.autostart.skipped", reason="api_not_answering")
    assert machine.port_file() == previous
    assert machine.listeners() == machine.api_processes() == {api.pid}
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED
    os.kill(api.pid, signal.SIGCONT)
    assert machine.wait_answering()["pid"] == api.pid


@pytest.mark.skipif("aiteam" in sys.executable.lower(), reason="an interpreter path naming the OS is not unrelated")
@pytest.mark.parametrize("unknown", [False, True], ids=["unrelated", "unknown-identity"])
def test_first_start_only_chooses_another_port_for_a_verified_unrelated_process(machine, unknown):
    log = machine.root / "other-program.log"
    command = [sys.executable, "-c", _OTHER_PROGRAM, str(machine.port), str(log)]
    if unknown:
        command += ["site-wrapper-for-aiteam"]
    with subprocess.Popen(command, env=machine.env("tmp-other"), cwd=machine.root,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as other:
        try:
            wait_until(lambda: _listening(machine.port), 30, "the occupying program's listener")
            outcome = autostart(machine, "tmp-mcp")
            assert outcome.returncode == 0, outcome.stderr
            assert machine.listeners() == {other.pid}
            if unknown:
                assert not machine.service_record.exists() and machine.port_file() is None
                assert machine.events("api.autostart.skipped", reason="ownership_unknown")
                assert machine.events("api.autostart.spawn_attempt") == []
            else:
                adopted = int(machine.port_file())
                assert adopted not in (8000, machine.port)
                status, health = http(adopted, "/api/health")
                assert status == 200 and machine.listeners(adopted) == {health["pid"]}, health
            assert machine.events("api.termination.requested") == []
        finally:
            other.terminate()


def test_restart_recovers_a_stalled_idle_service_without_http_or_force(machine):
    """The recovery command from the timeout message is sufficient when the database proves idle."""
    started = autostart(machine, "tmp-first")
    assert started.returncode == 0, started.stderr
    previous = machine.wait_answering()
    stop_process(previous["pid"])
    restarted = machine.cli("service", "restart")
    assert restarted.returncode == 0, (restarted.stderr, restarted.stdout)
    current = machine.wait_answering()
    assert machine.listeners() == machine.api_processes() == {current["pid"]}
    assert current["pid"] != previous["pid"]
    assert current["db_path"] == previous["db_path"]
    assert current["provider"] == previous["provider"]
    assert machine.port_file() == str(machine.port)


@pytest.mark.parametrize("stale_identity", [False, True], ids=["stalled-api", "reused-pid"])
def test_explicit_cli_restart_checks_the_stalled_service_identity(machine, stale_identity):
    started = autostart(machine, "tmp-first")
    assert started.returncode == 0, started.stderr
    original = machine.wait_answering()["pid"]
    member = machine.seed_busy_member()
    stop_process(original)
    if stale_identity:
        state = json.loads(machine.service_record.read_bytes())
        # The PID could have been reused. Keep its numeric value but change the recorded birth time.
        state[machine.database.name]["created_at"] -= 60
        machine.service_record.write_text(json.dumps(state), encoding="utf-8")
    else:
        ordinary = machine.cli("service", "restart", "--json")
        assert ordinary.returncode != 0
        assert json.loads(ordinary.stdout)["reason"] == "busy_agents", ordinary.stdout
        assert machine.member(member) == ("busy", "T-at-work")
        assert machine.events("api.termination.requested") == []

    forced = machine.cli("service", "restart", "--force", "--json")
    outcome = json.loads(forced.stdout)
    if stale_identity:
        assert forced.returncode != 0, outcome
        assert machine.listeners() == machine.api_processes() == {original}
        assert machine.events("api.termination.requested") == []
        assert psutil.Process(original).status() == psutil.STATUS_STOPPED
    else:
        assert forced.returncode == 0, outcome
        successor = machine.wait_answering()["pid"]
        assert successor != original and machine.api_processes() == machine.listeners() == {successor}
        assert machine.port_file() == str(machine.port)
        assert {event["target_pid"] for event in machine.events("api.termination.requested")} == {original}
    assert machine.member(member) == ("busy", "T-at-work")
