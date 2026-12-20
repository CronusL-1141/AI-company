"""Fixtures of the channel identity tests: ``api`` is a world of tests/unit/api/identity/world.py."""

from __future__ import annotations

import asyncio
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from testlib import unhurried_detectors, use_home

from aiteam.api import cc_config_scope
from aiteam.api.app import create_app
from aiteam.services.notices import ledger
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository

from .world import Api


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """A migrated database, copied for every case (migrating each one costs a third of a second)."""
    path = tmp_path_factory.mktemp("identity-template") / "identity.db"

    async def migrate() -> None:
        await StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db()
        await close_db()

    asyncio.run(migrate())
    return path


@pytest.fixture(scope="module")
def app():
    """The real app, built once; each case binds its own repository and translator through deps."""
    built = create_app()

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    built.router.lifespan_context = no_lifespan
    return built


@pytest.fixture()
async def api(tmp_path, monkeypatch, template, app):
    home = tmp_path / "home"
    (home / ".aiteam").mkdir(parents=True)
    use_home(monkeypatch, home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("AITEAM_TOOLSETS", "default")  # no feedback introduction at the prompts
    unhurried_detectors(monkeypatch)  # a busy machine changes no answer (world.py)
    ledger.reset_memory()
    cc_config_scope.forget_all()
    shutil.copyfile(template, tmp_path / "identity.db")
    world = Api(tmp_path, app)
    monkeypatch.setattr("aiteam.api.codex_windows.discover", world.window_snapshot)
    monkeypatch.setattr("aiteam.api.codex_vscode.read_vscode_tabs", tuple)
    await world.start()
    project = await world.repo.create_project(name="identity", root_path=str(world.root))
    world.project_id = project.id
    yield world
    await world.stop()
    cc_config_scope.forget_all()
    ledger.reset_memory()
