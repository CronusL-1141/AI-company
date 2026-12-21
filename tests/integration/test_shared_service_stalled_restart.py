"""Explicit recovery of a stalled service: the restart command and its identity checks
before any signal.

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

import psutil
import pytest

from tests.integration.service_machine import (
    autostart,
    stop_process,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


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
