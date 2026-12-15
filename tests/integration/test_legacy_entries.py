"""Discover the released local service launchers through their on-disk registrations."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from aiteam.runtime.legacy_entries import cc_mcp_registrations, find_legacy_entries
from aiteam.runtime.provider import current, desktop_limit
from tests.integration.install_box import archive
from tests.integration.service_machine import StdioMCP, wait_until
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


@pytest.fixture
def finder_plugin(tmp_path, monkeypatch):
    checkout = archive("v1.18.2", tmp_path / "released plugin",
                       "plugin/.mcp.json", "plugin/.claude-plugin/plugin.json", "plugin/hooks/auto_install.py")
    plugin = checkout / "plugin"
    profile = tmp_path / "Claude profile"
    (profile / "plugins").mkdir(parents=True)
    key = "ai-team-os@ai-team-os"
    (profile / "plugins" / "installed_plugins.json").write_text(json.dumps({
        "version": 2,
        "plugins": {key: [{"scope": "user", "installPath": str(plugin), "version": "1.18.2"}]},
    }), encoding="utf-8")
    (profile / "settings.json").write_text(json.dumps({"enabledPlugins": {key: True}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return plugin, profile, key


def test_desktop_warns_about_the_released_plugin_from_finder(tmp_path, monkeypatch, finder_plugin):
    # Given an enabled registration using the released plugin's own manifest.
    plugin, profile, key = finder_plugin
    manifest = plugin / ".mcp.json"
    before = manifest.read_bytes()
    assert json.loads(before)["mcpServers"]["ai-team-os"]["command"] == "python3"

    def reject_process(*args, **kwargs):
        pytest.fail("Startup inspection must only read files")

    monkeypatch.setattr(subprocess, "Popen", reject_process)

    # When desktop setup checks which registered launchers could own this database.
    limit = desktop_limit(tmp_path / "database.sqlite")

    # Then it reports the enabled launcher and gives an update for this profile.
    assert limit is not None
    assert limit.reason == "legacy_launcher"
    assert "版本未知" in str(limit)
    assert "发现 1.19.0 之前" not in str(limit)
    assert str(plugin) in str(limit)
    profile_arg = shlex.quote(f"CLAUDE_CONFIG_DIR={profile}")
    assert f"env {profile_arg} claude plugin marketplace update ai-team-os" in str(limit)
    assert f"env {profile_arg} claude plugin update {key}" in str(limit)
    assert "打开一次 Claude Code" in str(limit)
    assert desktop_limit(tmp_path / "database.sqlite", switching=True).reason == "legacy_launcher"
    assert cc_mcp_registrations() == ()
    assert find_legacy_entries() == ()
    assert manifest.read_bytes() == before


def test_finder_recognizes_the_registered_plugin_without_the_install_hook(tmp_path, finder_plugin):
    plugin, _, _ = finder_plugin
    (plugin / "hooks" / "auto_install.py").unlink()
    limit = desktop_limit(tmp_path / "database.sqlite")
    assert limit is not None and limit.reason == "legacy_launcher" and "版本未知" in str(limit)


@pytest.mark.skipif(not Path("/usr/bin/python3").is_file(), reason="Requires the stock system Python")
def test_desktop_distinguishes_the_registered_current_plugin_from_finder(tmp_path, finder_plugin):
    plugin, _, _ = finder_plugin
    manifest = plugin / ".mcp.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    registration = document["mcpServers"]["ai-team-os"]
    # Select the current code while keeping the relative launcher and Finder PATH.
    registration["env"] = {"PYTHONPATH": current().code_root}
    manifest.write_text(json.dumps(document), encoding="utf-8")

    db = tmp_path / "database.sqlite"
    limit = desktop_limit(db)
    assert limit is not None
    assert limit.reason == "unregistered_source"
    assert "打开一次 Claude Code" in str(limit)
    assert "desktop switch --to package" in str(limit)
    assert desktop_limit(db, switching=True) is None


@pytest.mark.parametrize("mode", [
    "disabled-plugin", "disabled-entry", "manual-address", "other-db", "bad-config", "impostor",
])
def test_finder_does_not_block_for_inactive_or_unrelated_plugins(tmp_path, finder_plugin, mode):
    plugin, profile, key = finder_plugin
    manifest = plugin / ".mcp.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    registration = document["mcpServers"]["ai-team-os"]
    if mode == "disabled-plugin":
        (profile / "settings.json").write_text(json.dumps({"enabledPlugins": {key: False}}), encoding="utf-8")
    elif mode == "disabled-entry":
        registration["enabled"] = False
    elif mode == "manual-address":
        registration["env"] = {"AITEAM_API_URL": "http://127.0.0.1:39181"}
    elif mode == "other-db":
        registration["env"] = {"AITEAM_DB_PATH": str(tmp_path / "other.sqlite")}
    elif mode == "bad-config":
        registration["env"] = "malformed"
    elif mode == "impostor":
        metadata = plugin / ".claude-plugin" / "plugin.json"
        info = json.loads(metadata.read_text(encoding="utf-8"))
        info["repository"] = "https://example.invalid/ai-team-os"
        metadata.write_text(json.dumps(info), encoding="utf-8")
    manifest.write_text(json.dumps(document), encoding="utf-8")

    assert desktop_limit(tmp_path / "database.sqlite") is None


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
