"""Discover the released local service launchers through their on-disk registrations."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tomllib

import pytest

from aiteam.runtime.legacy_entries import find_legacy_entries
from tests.integration.install_box import archive
from tests.integration.service_machine import StdioMCP, wait_until
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


def test_registered_v1_18_2_mcp_is_found_after_its_api_stops(machine, monkeypatch):
    # Given a real v1.18.2 source install and its user MCP registration.
    checkout = archive("v1.18.2", machine.root / "registered checkout",
                       "src/aiteam", "pyproject.toml", "install.py", "plugin")
    source = checkout / "src"
    config = machine.home / ".claude.json"
    registration = {
        "command": sys.executable,
        "args": ["-m", "aiteam.mcp.server"],
        "env": {"PYTHONPATH": str(source)},
    }
    config.write_text(json.dumps({"mcpServers": {"ai-team-os": registration}}), encoding="utf-8")
    before = config.read_bytes()

    with_running_mcp = StdioMCP(machine, "tmp-old", source=source)
    try:
        with_running_mcp.initialize()
        assert machine.wait_answering()["version"] == "1.18.2"
        pid, = machine.listeners()
        os.kill(pid, signal.SIGTERM)
        wait_until(lambda: not machine.api_processes() and not machine.listeners(), 30, "old API exit")
    finally:
        with_running_mcp.close()

    # When the current installation reads the isolated machine's launch registrations.
    monkeypatch.setenv("HOME", str(machine.home))
    entries = find_legacy_entries(db_path=machine.database)

    # Then the registration stays actionable and the machine stays stopped.
    entry, = entries
    assert (entry.location, entry.kind, entry.version, entry.code_root) == (
        config, "source", "1.18.2", source,
    )
    assert "install.py" in entry.update_command and "--update" in entry.update_command
    assert config.read_bytes() == before
    assert not machine.listeners() and not machine.api_processes()


def test_registered_tagged_codex_helper_is_read_without_running_it(machine, monkeypatch):
    checkout = archive("v1.18.2", machine.root / "Codex source",
                       "src/aiteam", "pyproject.toml", "scripts/codex_runtime.py",
                       "scripts/codex_adapter.py", "plugin")
    home = machine.home / ".codex"
    home.mkdir()
    config = home / "config.toml"
    config.write_text(f'[mcp_servers.ai-team-os]\nurl = "{machine.url}/mcp/"\n', encoding="utf-8")
    helper = checkout / "scripts" / "codex_runtime.py"
    configured = subprocess.run(
        [sys.executable, str(helper), "configure", "--api-url", machine.url, "--runtime-dir",
         str(home / "runtime")],
        cwd=machine.root, env=machine.env("tmp-codex", pythonpath=checkout / "src"),
        capture_output=True, text=True, timeout=30,
    )
    assert configured.returncode == 0, configured.stderr
    before = config.read_text(encoding="utf-8")
    command = tomllib.loads(before)["mcp_servers"]["ai-team-os"]["http_headers_helper"]
    started = subprocess.run(
        shlex.split(command), cwd=machine.root, env=machine.env("tmp-codex"),
        capture_output=True, text=True, timeout=60,
    )
    assert started.returncode == 0, started.stderr
    assert machine.wait_answering()["version"] == "1.18.2"
    pid, = machine.listeners()
    os.kill(pid, signal.SIGTERM)
    wait_until(lambda: not machine.api_processes() and not machine.listeners(), 30, "old Codex API exit")

    monkeypatch.setenv("HOME", str(machine.home))
    monkeypatch.setenv("CODEX_HOME", str(home))
    entry, = find_legacy_entries(db_path=machine.database)
    assert (entry.location, entry.kind, entry.version, entry.code_root, entry.host) == (
        config, "source", "1.18.2", checkout / "src", "codex",
    )
    assert "pull --ff-only" in entry.update_command
    assert "scripts/codex_runtime.py" in entry.update_command and "configure" in entry.update_command
    assert config.read_text(encoding="utf-8") == before
    assert not machine.listeners() and not machine.api_processes()

    config.write_text(before + "\nenabled = false\n", encoding="utf-8")
    assert find_legacy_entries(db_path=machine.database) == ()
