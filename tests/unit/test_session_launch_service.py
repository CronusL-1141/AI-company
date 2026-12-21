"""The requester, the window and the API each have independent lifetimes."""

import asyncio
from uuid import uuid4

import pytest
from testlib import use_home

from aiteam.api import deps, launch_arrivals
from aiteam.api.routes import system
from aiteam.api.session_launch import files, service, settings, windows
from aiteam.clock import utc_now
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchOutcome, SessionLaunch


@pytest.fixture
async def launches(tmp_path, monkeypatch, migrated_db):
    use_home(monkeypatch, tmp_path)
    monkeypatch.setattr(files, "os_data_dir", lambda: tmp_path)
    monkeypatch.setattr(launch_arrivals, "_db_url", None)
    monkeypatch.setattr(launch_arrivals, "_pending", False)
    monkeypatch.setattr(settings, "_unavailable", None)
    db = migrated_db(tmp_path / 'history.db')
    repo = StorageRepository(db_url=db)
    await repo.init_db()
    store = SessionLaunchStore(db)
    row = SessionLaunch(host="codex", project_id="p", cwd=str(tmp_path), prompt="a")
    try:
        yield repo, store, row
    finally:
        await service.drain(5)
        await get_engine(db).dispose()


async def test_abandoned_preparation_is_unknown_then_can_arrive(launches):
    repo, store, row = launches
    await store.create(row)
    other = row.model_copy(update={"id": str(uuid4()), "status": "manual"})
    await store.create(other)
    await launch_arrivals.start(repo)
    await launch_arrivals.start(repo)
    old = await store.get(row.id)
    assert old.status == "unknown" and old.reason == "interrupted"
    assert (await store.get(other.id)).status == "manual"
    arrived = await store.bind(host="codex", session_id=str(uuid4()), launch_id=row.id, cwd=row.cwd, at=utc_now())
    assert arrived.status == "arrived"


async def test_disconnected_request_does_not_cancel_launch(launches, monkeypatch):
    repo, store, row = launches
    await launch_arrivals.start(repo)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def hold(record, folder, *, focus):
        started.set()
        await finish.wait()
        return LaunchOutcome(status="opened", actual_where="terminal")

    monkeypatch.setattr(windows, "open_window", hold)
    request = asyncio.create_task(service.submit(store, row, language="en", focus=False))
    await asyncio.wait_for(started.wait(), 5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert (await store.get(row.id)).status == "preparing"
    finish.set()
    await service.drain(5)
    assert (await store.get(row.id)).status == "opened"


async def test_shutdown_shares_existing_drain_budget(launches, monkeypatch):
    calls = []

    async def drain(timeout=None, *, leave_leftovers=False):
        calls.append(("launch", timeout, leave_leftovers))

    monkeypatch.setenv("AITEAM_DIAGNOSTICS_ENABLED", "0")
    monkeypatch.setattr(deps, "drain_launches", drain)
    monkeypatch.setattr(deps, "_hook_translator", None)
    monkeypatch.setattr(deps, "_repository", None)
    monkeypatch.setattr(system, "_wal_checkpoint_best_effort", lambda: calls.append("checkpoint"))
    monkeypatch.setattr(system.os, "_exit", lambda code: calls.append("exit"))
    await system._delayed_exit()
    assert calls == [("launch", deps.BACKGROUND_DRAIN_TIMEOUT_SECONDS, True), "checkpoint", "exit"]
