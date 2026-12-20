"""Fixtures of the wake push tests: ``wake`` is a world of tests/unit/api/wake_push/world.py.

It reuses the channel identity world's database template and app (tests/unit/api/identity).
"""

from __future__ import annotations

import shutil

import pytest
from testlib import unhurried_detectors, unhurried_wake_push, use_home

from aiteam.api import cc_config_scope, settings_file
from aiteam.api.wake_push import registry, switches
from aiteam.services.notices import ledger
from aiteam.types import HarnessId

from ..codex_layout import make_codex_home
from ..identity.conftest import app, template  # noqa: F401 - shared fixtures
from .world import RecordingTransport, WakeWorld


@pytest.fixture(params=[False, True], ids=["default-home", "account-home"])
def profile_home(tmp_path, request):
    return make_codex_home(tmp_path / "user", linked=request.param)


@pytest.fixture()
def transports(monkeypatch) -> dict[HarnessId, RecordingTransport]:
    """A recording transport registered for each host, as the transport modules would be."""
    made = {HarnessId.CLAUDE_CODE: RecordingTransport(), HarnessId.CODEX: RecordingTransport()}
    for harness, transport in made.items():
        monkeypatch.setitem(registry.TRANSPORTS, harness, transport)
    return made


@pytest.fixture()
async def wake(tmp_path, monkeypatch, template, app, transports):  # noqa: F811 - the shared fixtures
    home = tmp_path / "home"
    (home / ".aiteam").mkdir(parents=True)
    use_home(monkeypatch, home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("AITEAM_TOOLSETS", "default")
    monkeypatch.setattr(settings_file, "config_path", lambda: tmp_path / "wake_config.json")
    unhurried_detectors(monkeypatch)
    unhurried_wake_push(monkeypatch)
    # Availability reads the launch: a plain loopback one, whatever runs these tests.
    monkeypatch.setattr(switches, "_command_lines", lambda: [["python3", "-m", "aiteam", "up"]])
    for name in ("UVICORN_HOST", "WEB_CONCURRENCY"):
        monkeypatch.delenv(name, raising=False)
    ledger.reset_memory()
    cc_config_scope.forget_all()
    shutil.copyfile(template, tmp_path / "identity.db")
    world = WakeWorld(tmp_path, app, transports)
    monkeypatch.setattr("aiteam.api.codex_windows.discover", world.window_snapshot)
    monkeypatch.setattr("aiteam.api.codex_vscode.read_vscode_tabs", tuple)
    await world.start()
    project = await world.repo.create_project(name="identity", root_path=str(world.root))
    world.project_id = project.id
    yield world
    await world.stop()
    switches.stop()
    cc_config_scope.forget_all()
    ledger.reset_memory()
