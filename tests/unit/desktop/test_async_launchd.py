"""Run CLI operations while launchd still lists a job after accepting bootout."""

import json
import sqlite3
import subprocess
from contextlib import closing

import pytest
from typer.testing import CliRunner
from unit.desktop.payload_fixture import build_payload
from unit.desktop.test_login_service import isolated_service, reject_external_call
from unit.desktop.test_resident_manager import Launchctl, configure, mutations

from aiteam.cli.app import app
from aiteam.desktop import layout, removal_processes, resident


class DesktopLaunchctl(Launchctl):
    def __init__(self, home, program, system):
        super().__init__(home, program)
        self.system = system

    def __call__(self, argv, **options):
        was_loaded = self.loaded
        result = super().__call__(argv, **options)
        if not was_loaded and self.loaded:
            self.system.enable(self.system.root)
        elif was_loaded and not self.loaded:
            self.system.disable(self.system.root)
        return result


@pytest.fixture
def logged_in(package, sandbox, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", reject_external_call)
    system = isolated_service(sandbox, monkeypatch)
    with closing(sqlite3.connect(system.db)) as connection:
        connection.execute("CREATE TABLE original (value TEXT)")
        connection.execute("INSERT INTO original VALUES ('saved user data')")
        connection.commit()
    manager = DesktopLaunchctl(sandbox, layout.executable(system.root, "aiteam-host"), system)
    configure(manager, "darwin", monkeypatch)
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    resident.initialize(system.root)
    assert mutations(manager) == ["bootstrap"] and system.live
    return system, manager


@pytest.mark.parametrize("action, arguments, expected", [
    ("restart", ("service", "restart"), {"state": "running", "manager": "resident"}),
    ("stop", ("service", "stop"), {"paused": True}),
    ("resident-off", ("service", "resident", "off"), {"enabled": False}),
    ("update", ("desktop", "update"), {"build_id": "upgraded"}),
    ("uninstall", ("desktop", "uninstall"), {"action": "uninstall", "pending": []}),
], ids=["restart", "stop", "resident-off", "update", "uninstall"])
def test_running_desktop_accepts_the_first_command_during_asynchronous_unload(logged_in, action, arguments, expected):
    # Given a running login job whose first query after bootout still finds it.
    system, manager = logged_in
    before = system.live.pid
    original = system.db.read_bytes()
    if action == "update":
        medium = system.root.parent / "new-release"
        build_payload(medium, "upgraded")
        arguments = (*arguments, "--payload", str(medium))

    # When the user runs the command once.
    result = CliRunner().invoke(app, [*arguments, "--json"])

    # Then the saved state, registered job and original data reflect the operation.
    assert result.exit_code == 0, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert {key: payload[key] for key in expected} == expected
    assert manager.unload_probes == 2
    assert mutations(manager).count("bootout") == 1
    if action in {"restart", "update"}:
        assert manager.loaded and system.live.pid != before
        assert manager.path.is_file() and (system.root / "resident-registration.json").is_file()
    else:
        assert not manager.loaded and not manager.path.exists()
        assert not (system.root / "resident-registration.json").exists()
    if action == "stop":
        assert system.live is None
    elif action == "resident-off":
        assert system.live.manager == "on_demand"
    elif action == "update":
        assert system.live.build_id == "upgraded"
    elif action == "uninstall":
        assert payload["removed"] > 0 and not (system.root / "CURRENT").exists()
    assert system.db.read_bytes() == original
