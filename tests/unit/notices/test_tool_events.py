"""E41: a session is told at its start why Claude Code will not hand its tool events to OS.

Through the notice route on a file database, with the settings files a session reads: the
sandbox and the http hook allowlist in the user's and in the project's settings, an install
made with a Claude Code that had no http hooks, and a service that moved to another port.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.hooks import hook_core, hook_versions, http_hooks
from aiteam.services.notices import detectors
from aiteam.services.notices.detectors.tool_events import ToolEventsDetector
from aiteam.storage import local_service

from .conftest import api_client, write_json
from .test_host_contract_api import _start

URL = "http://127.0.0.1:8000"
SANDBOX = {"sandbox": {"enabled": True}}
LETS_OS = {"sandbox": {"enabled": True, "network": {"allowedDomains": ["github.com", "127.0.0.1"]}}}


@pytest.fixture(autouse=True)
def tool_events_only(isolated_home, tmp_path, monkeypatch):
    monkeypatch.setattr(detectors, "REGISTRY", (ToolEventsDetector(),))
    monkeypatch.setattr(http_hooks, "_managed_folder", lambda: tmp_path / "managed")


@pytest.fixture
def project(tmp_path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
def db(tmp_path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'notices.db'}"


def _registered(url: str = URL, **settings) -> dict:
    """A settings.json with what the installer registers, and the user's own settings."""
    surface = http_hooks.entries(url, lambda script, arg: f'python3 "/x/hooks/ai-team-os/{script}" {arg}')
    return hook_versions.merge_registration(settings, surface, lambda _command: False)[0]


async def _told(db: str, project: Path, session: str = "s1") -> str:
    async with api_client(db) as (client, _):
        return (await _start(client, "cc", session, cwd=project))["user_text"]


def _line(reason: str, **params) -> str:
    return "[AI Team OS] " + http_hooks.USER_LINES[reason]["en"].format(host="127.0.0.1", **params)


@pytest.mark.parametrize("scope", ["user", "project"])
@pytest.mark.parametrize(("sandbox", "reason"), [({}, ""), (SANDBOX, "sandbox"), (LETS_OS, "")],
                         ids=["no-sandbox", "blocked", "allowed"])
async def test_the_sandbox_in_the_users_or_the_projects_settings(isolated_home, project, db, sandbox, scope, reason):
    write_json(isolated_home / ".claude" / "settings.json", _registered(**(sandbox if scope == "user" else {})))
    if scope == "project":
        write_json(project / ".claude" / "settings.json", sandbox)
    assert await _told(db, project) == (_line(reason) if reason else "")


async def test_the_line_goes_once_the_user_lets_os_through(isolated_home, project, tmp_path, db):
    """Each folder has its own finding: the sandbox can be on in one project only."""
    write_json(isolated_home / ".claude" / "settings.json", _registered())
    write_json(project / ".claude" / "settings.local.json", SANDBOX)
    other = tmp_path / "other"
    other.mkdir()

    async def active() -> list[str]:
        async with api_client(db) as (client, _):
            listed = (await client.get("/api/notices", params={"status": "active", "language": "en"})).json()["items"]
        return [row["design_number"] for row in listed]

    assert await _told(db, project) == _line("sandbox")
    assert await _told(db, other, "s2") == ""
    assert await active() == ["E41"], "another folder's session does not clear it"
    write_json(project / ".claude" / "settings.json", {"sandbox": {"network": {"allowedDomains": ["127.0.0.1"]}}})
    assert await _told(db, project, "s3") == ""
    assert await active() == []


async def test_an_allowlist_without_os(isolated_home, project, db):
    write_json(isolated_home / ".claude" / "settings.json",
               _registered(allowedHttpHookUrls=["https://hooks.example.com/*"]))
    assert await _told(db, project) == _line("allowlist")


@pytest.mark.parametrize(("kind", "version", "reason"), [
    ("source", "2.1.62", "old_cc"), ("plugin", "2.1.62", "old_cc_plugin"), ("package", "2.1.62", "old_cc_desktop"),
    ("source", "2.1.355", ""),
])
async def test_an_install_made_with_a_claude_code_without_http_hooks(isolated_home, project, db, kind, version, reason):
    write_json(isolated_home / ".claude" / "settings.json", {"hooks": {}})
    hook_versions.append_install_record(hook_core.os_data_dir(), {
        "host": "cc", "kind": kind, "config_dir": str(paths.own_cc_config_dir()), "cc_version": version})
    assert await _told(db, project) == (_line(reason, version=version) if reason else "")


async def test_processes_still_registered_deliver_on_any_version(isolated_home, project, db):
    """The desktop app of v1.19.0 updated itself: it leaves its own registration, a process for every event."""
    write_json(isolated_home / ".claude" / "settings.json", {"hooks": {"PostToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": 'aiteam-host hook cc /x/hooks/ai-team-os/send_event.py PostToolUse'}]}]}})
    hook_versions.append_install_record(hook_core.os_data_dir(), {
        "host": "cc", "kind": "package", "config_dir": str(paths.own_cc_config_dir()), "cc_version": "2.1.62"})
    assert await _told(db, project) == ""


@pytest.mark.parametrize("moved", [False, True], ids=["same-port", "another-port"])
async def test_a_registration_left_at_the_services_old_port(isolated_home, project, tmp_path, db, moved):
    with socket.socket() as here, socket.socket() as elsewhere:
        for bound in (here, elsewhere):
            bound.bind((paths.API_HOST, 0))
        own, old = (paths.api_url_for(bound.getsockname()[1]) for bound in (here, elsewhere))
        local_service.publish_address(tmp_path / "notices.db", own)
        write_json(isolated_home / ".claude" / "settings.json", _registered(old if moved else own))
        assert await _told(db, project) == (_line("address") if moved else "")


async def test_a_plugin_that_carries_the_registration_counts(isolated_home, project, tmp_path, db):
    """settings.json is the user's link, so the self-heal keeps the http hooks in the plugin's own manifest."""
    plugin = tmp_path / "plugin"
    write_json(plugin / "hooks" / "hooks.json", _registered())
    write_json(isolated_home / ".claude" / "plugins" / "installed_plugins.json", {
        "plugins": {"ai-team-os@market": [{"installPath": str(plugin), "version": "9.0.0"}]}})
    write_json(isolated_home / ".claude" / "settings.json",
               {**SANDBOX, "enabledPlugins": {"ai-team-os@market": True}})
    assert await _told(db, project) == _line("sandbox")
    assert "127.0.0.1" in json.dumps(_registered())
