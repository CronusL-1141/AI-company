"""The real last pre-lock API can be upgraded only by the installation that started it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import aiteam
from tests.integration.service_machine import (
    FROZEN_V1_18_2_AUTOSTART,
    StdioMCP,
    autostart,
    legacy_install,
    other_install,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


def test_install_upgrades_only_its_own_pre_lock_stdio_api(machine, tmp_path):
    """A new install leaves the old service alone. Updating its original directory replaces it."""
    original = legacy_install(tmp_path / "installed")
    incoming = other_install(tmp_path / "incoming", f"{aiteam.__version__}.post1")
    previous = StdioMCP(machine, "tmp-original", source=original, autostart_file=FROZEN_V1_18_2_AUTOSTART)
    try:
        previous.initialize()
        assert machine.wait_answering()["version"] == "1.18.2"
        before = machine.listeners()
        assert len(before) == 1
        assert not machine.service_record.exists()

        guest = autostart(machine, "tmp-guest", source=incoming)
        assert guest.returncode == 0
        assert machine.listeners() == before
        assert not machine.service_record.exists()
        assert machine.events("api.shutdown.requested") == []

        # Replace only the code on disk. Keep the old API and its client alive.
        original.rename(original.with_name("old-src"))
        incoming.rename(original)
        upgraded = autostart(machine, "tmp-upgraded", source=original)
        assert upgraded.returncode == 0, upgraded.stderr
        health = machine.wait_answering()
        assert health["version"] == f"{aiteam.__version__}.post1", upgraded.stderr
        assert Path(health["provider"]["code_root"]).samefile(original)
        assert machine.listeners().isdisjoint(before)
        assert machine.listeners() == machine.api_processes() == {health["pid"]}
        assert machine.port_file() == str(machine.port)
    finally:
        previous.close()


def test_stop_keeps_the_original_address_and_start_resumes_the_published_identity(machine):
    """Stopping is durable and a stale paused record cannot hide the newly published listener."""
    assert autostart(machine, "tmp-once").returncode == 0
    original = machine.wait_answering()
    stopped = machine.cli("service", "stop", "--json")
    assert stopped.returncode == 0, stopped.stdout
    assert json.loads(stopped.stdout)["state"] == "paused"
    assert not machine.listeners()
    assert autostart(machine, "tmp-passive").returncode == 0
    assert not machine.listeners()
    restarted = machine.cli("service", "start", "--json")
    assert restarted.returncode == 0, restarted.stdout
    active = machine.wait_answering()
    assert active["provider"] == original["provider"]
    assert active["pid"] != original["pid"]
    durable = json.loads(machine.service_record.read_bytes())[machine.database.name]
    assert durable["state"] == "running" and not durable["paused"]
    assert durable["pid"] == active["pid"] and durable["port"] == machine.port
    assert machine.listeners() == {active["pid"]}


def test_a_missing_provider_transfers_only_after_the_replacement_answers(machine, tmp_path):
    original = other_install(tmp_path / "removed-install", aiteam.__version__)
    assert autostart(machine, "tmp-other", source=original).returncode == 0
    first = machine.wait_answering()
    assert Path(first["provider"]["code_root"]).samefile(original)
    assert machine.cli("service", "stop", "--json").returncode == 0
    assert not machine.listeners()
    original.parent.rename(tmp_path / "removed")
    previous = machine.service_record.read_bytes()
    assert machine.cli("service", "status", "--json").returncode == 0
    assert machine.service_record.read_bytes() == previous
    resumed = machine.cli("service", "start", "--json")
    assert resumed.returncode == 0, resumed.stdout
    report = json.loads(resumed.stdout)
    health = machine.wait_answering()
    durable = json.loads(machine.service_record.read_bytes())[machine.database.name]
    assert machine.listeners() == {health["pid"]} and health["pid"] != first["pid"]
    assert Path(health["provider"]["code_root"]).samefile(Path(aiteam.__file__).parents[1])
    assert durable["provider"] == report["provider"]
    assert durable["pid"] == health["pid"] and durable["port"] == machine.port
    assert str(original) in report["message"] and health["provider"]["code_root"] in report["message"]
