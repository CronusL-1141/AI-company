"""The API is stopped while a session, the Codex helper or the CLI starts: none starts
another, and the service lock holds until a usable address is published.

Part of 7.2 "API 应答慢" of docs/shared-local-service-design.md (batch 1, task fe83124f):
the API stops answering (SIGSTOP: it keeps its listening socket, connections still
complete, nothing replies) while clients start. No client starts a second API, moves
the address or stops the silent one; once it continues, every client uses it.

The cases of 7.2 are split by situation over several files, so a run that hands out
whole files runs them side by side: most of their time is spent waiting out the
product's decision windows.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys

import api_stand_in
import psutil
import pytest

from tests.integration.service_machine import (
    WAIT_SECONDS,
    StdioMCP,
    autostart,
    channel_messages,
    codex_helper,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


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
