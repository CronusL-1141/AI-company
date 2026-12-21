"""Another program holds the registered port: the session reports it and sends that
program nothing but health checks; a first start moves only for a verified unrelated one.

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
import socket
import subprocess
import sys

import pytest

from tests.integration.service_machine import (
    StdioMCP,
    autostart,
    channel_messages,
    http,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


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
