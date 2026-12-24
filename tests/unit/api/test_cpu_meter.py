"""The API's CPU meter: CPU by background task, request route and named step, per hour.

Batch 0 of the architecture work (docs/architecture-optimization-design.md 4.1): every
later API-side acceptance reads these sums, so each test checks the attribution itself:
a unit gets the CPU its own steps and thread work burned and not its neighbours'.
CPU is burned by spinning on the thread CPU clock, so a loaded machine slows the test
down but cannot change what is measured.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import timedelta

import anyio
import httpx
import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware

from aiteam.api import cpu_meter as cpu_meter_module
from aiteam.api import request_ledger as ledger_module
from aiteam.api.cpu_meter import CpuMeter
from aiteam.api.request_ledger import CpuMeterMiddleware, RequestLedger
from aiteam.api.state_reaper import StateReaper
from aiteam.clock import utc_now

SPIN = 0.03  # seconds of CPU per burn


def burn(seconds: float = SPIN) -> None:
    """Use this much CPU on the calling thread."""
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        pass


def ms(seconds: float) -> float:
    return seconds * 1000


class Hour:
    """A bucket label the test moves by hand."""

    def __init__(self, label: str = "2026-12-21T10") -> None:
        self.label = label

    def __call__(self) -> str:
        return self.label


class _Bus:
    def __init__(self) -> None:
        self.rollups: list[dict] = []

    async def emit(self, event_type, _source, data, **_kw):
        if event_type == ledger_module.ROLLUP_EVENT:
            self.rollups.append(data)


def keys(meter: CpuMeter) -> dict[str, dict]:
    snapshot = meter.snapshot()
    assert snapshot is not None
    return snapshot["keys"]


async def hot() -> None:
    burn()


async def cold() -> None:
    await asyncio.sleep(0.01)


async def test_each_task_is_charged_its_own_steps_not_its_neighbours():
    meter = CpuMeter(Hour())
    with meter.installed(asyncio.get_running_loop()):
        await asyncio.gather(asyncio.create_task(hot()), asyncio.create_task(cold()))
        sums = keys(meter)
    assert sums["task hot"]["loop_ms"] >= ms(SPIN) * 0.9
    assert sums["task hot"]["n"] == 1
    assert sums["task cold"]["loop_ms"] < ms(SPIN) / 3


async def test_spawned_tasks_and_thread_work_are_charged_to_the_spawner():
    async def spawner() -> None:
        await asyncio.create_task(hot())  # a child task inherits its parent's unit
        await asyncio.to_thread(burn)  # thread-pool work is charged to the submitter

    meter = CpuMeter(Hour())
    with meter.installed(asyncio.get_running_loop()):
        await asyncio.create_task(spawner())
        await asyncio.sleep(0)  # the worker hands its CPU to the loop with call_soon_threadsafe
        sums = keys(meter)
    assert sums["task test_spawned_tasks_and_thread_work_are_charged_to_the_spawner.<locals>.spawner"][
        "loop_ms"] >= ms(SPIN) * 0.9
    assert sums["task test_spawned_tasks_and_thread_work_are_charged_to_the_spawner.<locals>.spawner"][
        "thread_ms"] >= ms(SPIN) * 0.9
    assert "task hot" not in sums


async def test_a_scope_takes_its_stretch_across_awaits_and_counts_entries():
    meter = CpuMeter(Hour())

    async def step() -> None:
        burn(0.005)
        with meter.scope("reaper.watermark"):
            burn()
            await asyncio.sleep(0)
            burn()
        burn(0.005)

    with meter.installed(asyncio.get_running_loop()):
        await asyncio.create_task(step())
        sums = keys(meter)
    assert sums["scope reaper.watermark"]["n"] == 1
    assert sums["scope reaper.watermark"]["loop_ms"] >= ms(2 * SPIN) * 0.9
    assert sums["task test_a_scope_takes_its_stretch_across_awaits_and_counts_entries.<locals>.step"][
        "loop_ms"] < ms(SPIN)


def _spin_app(meter: CpuMeter) -> FastAPI:
    """A route that burns CPU behind a BaseHTTPMiddleware, which runs the route in a child task."""
    app = FastAPI()

    @app.get("/spin/{n}")
    async def spin(n: int) -> dict:
        for _ in range(n):
            burn()
        return {"n": n}

    class _Passthrough(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app.add_middleware(_Passthrough)
    app.add_middleware(CpuMeterMiddleware, meter=meter)
    return app


async def test_a_request_is_charged_by_its_route_template_through_child_tasks():
    meter = CpuMeter(Hour())
    with meter.installed(asyncio.get_running_loop()):
        transport = httpx.ASGITransport(app=_spin_app(meter))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/spin/2")).status_code == 200
            assert (await client.get("/spin/0")).status_code == 200
            for stray in ("/a", "/b/c"):
                assert (await client.get(stray)).status_code == 404
        sums = keys(meter)
    route = sums["request GET /spin/{n}"]
    assert route["n"] == 2
    assert route["loop_ms"] >= ms(2 * SPIN) * 0.9
    assert sums["request GET (no route)"]["n"] == 2  # stray paths share one key


async def test_an_hour_ends_into_its_own_rollup_even_with_no_request_in_it():
    hour = Hour("2026-12-21T10")
    meter = CpuMeter(hour)
    bus = _Bus()
    ledger = RequestLedger(bus, meter=meter)
    with meter.installed(asyncio.get_running_loop()):
        await asyncio.create_task(hot())
        hour.label = "2026-12-21T11"  # an idle hour: background work, no request
        meter.poll()  # a step past the edge sees the new label (steps poll it every second)
        await asyncio.create_task(cold())
        hour.label = "2026-12-21T12"
        await ledger.observe_bucket("2026-12-21T12")  # the first request after the idle hours
    by_bucket = {rollup["bucket"]: rollup for rollup in bus.rollups}
    assert sorted(by_bucket) == ["2026-12-21T10", "2026-12-21T11"]
    ten = by_bucket["2026-12-21T10"][ledger_module.CPU]
    assert ten["keys"]["task hot"]["loop_ms"] >= ms(SPIN) * 0.9
    assert ten["loop_ms"] >= ten["keys"]["task hot"]["loop_ms"]
    assert ten["process_ms"] >= ten["loop_ms"]
    assert "task hot" not in by_bucket["2026-12-21T11"][ledger_module.CPU]["keys"]
    assert by_bucket["2026-12-21T11"]["total"] == 0


async def test_the_exit_flush_rolls_up_the_open_hour():
    meter = CpuMeter(Hour())
    bus = _Bus()
    ledger = RequestLedger(bus, meter=meter)
    with meter.installed(asyncio.get_running_loop()):
        await asyncio.create_task(hot())
        await ledger.flush_all()
    (final,) = bus.rollups
    assert final["final"] is True
    assert final[ledger_module.CPU]["keys"]["task hot"]["loop_ms"] >= ms(SPIN) * 0.9


async def test_anyio_cancel_scopes_still_reach_metered_tasks():
    """anyio reads a task's coroutine state to deliver a cancellation; the wrapper must answer for it."""
    meter = CpuMeter(Hour())
    with meter.installed(asyncio.get_running_loop()):
        async def group() -> None:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(anyio.sleep_forever)
                await anyio.sleep(0)
                tasks.cancel_scope.cancel()

        await asyncio.wait_for(asyncio.create_task(group()), timeout=5)


async def test_a_task_keeps_the_options_newer_pythons_hand_to_the_factory():
    """Found by the v1.19.1 release matrix: from Python 3.13.3 on, and in uvloop, the loop passes every option of
    ``create_task`` to the factory. The meter took ``context`` only, so no API started there."""
    loop = asyncio.get_running_loop()
    options = {"name": "named", **({"eager_start": False} if sys.version_info >= (3, 12) else {})}
    with CpuMeter(Hour()).installed(loop):
        task = loop.get_task_factory()(loop, cold(), **options)
        assert task.get_name() == "named"
        await task


async def test_uninstalling_restores_the_loop_and_stops_charging():
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    meter = CpuMeter(Hour())
    with meter.installed(loop):
        assert loop.get_task_factory() is not previous
    assert loop.get_task_factory() is previous
    assert not meter.active and meter.snapshot() is None
    await asyncio.create_task(hot())
    await asyncio.to_thread(burn)
    assert meter.closed_labels() == [] and meter.snapshot() is None


async def test_reaper_steps_are_metered_as_scopes(monkeypatch):
    meter = CpuMeter(Hour())
    monkeypatch.setattr("aiteam.api.state_reaper.cpu_meter", meter)

    async def watermark() -> None:
        burn()

    with meter.installed(asyncio.get_running_loop()):
        reaper = StateReaper.__new__(StateReaper)
        await asyncio.create_task(reaper._run_cycle_steps((("watermark_backfill", watermark),)))
        sums = keys(meter)
    assert sums["scope state_reaper.watermark_backfill"]["n"] == 1
    assert sums["scope state_reaper.watermark_backfill"]["loop_ms"] >= ms(SPIN) * 0.9


@pytest.fixture()
def real_app_stack(tmp_path, monkeypatch):
    """The production app (middleware stack and routes) on a temporary database, plus a fresh meter and ledger."""
    from aiteam.api import app as app_module
    from aiteam.api import debug_log, deps
    from aiteam.api import event_bus as event_bus_module
    from aiteam.api.ws.manager import ConnectionManager

    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_ENABLED", "0")
    monkeypatch.setattr(debug_log, "setup_debug_log", lambda: None)
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    monkeypatch.setattr(event_bus_module, "ws_manager", ConnectionManager())
    monkeypatch.setattr(event_bus_module.cfg, "SLACK_WEBHOOK_URL", "")
    hour = Hour()
    monkeypatch.setattr(ledger_module, "hour_bucket", lambda now=None: hour.label)  # the ledger's hour
    meter = CpuMeter(hour)
    monkeypatch.setattr(ledger_module, "cpu_meter", meter)
    return app_module.create_app(), deps, meter, hour, tmp_path / "rollup.sqlite"


async def test_the_real_app_rolls_request_cpu_into_the_events_table_by_route(real_app_stack, monkeypatch):
    from aiteam.api.event_bus import EventBus
    from aiteam.storage.connection import get_engine
    from aiteam.storage.repository import StorageRepository

    app, deps, meter, hour, database = real_app_stack
    database_url = f"sqlite+aiosqlite:///{database}"
    repo = StorageRepository(db_url=database_url)
    await repo.init_db()
    bus = EventBus(repo=repo)
    ledger = RequestLedger(bus, meter=meter)
    monkeypatch.setattr(ledger_module, "request_ledger", ledger)
    app.dependency_overrides.update({deps.get_repository: lambda: repo, deps.get_event_bus: lambda: bus})

    async def item(item_id: str) -> dict:
        burn()
        return {"item": item_id}

    # A route with a path parameter behind the production middleware stack: the key must be its template.
    app.add_api_route("/api/meter-probe/{item_id}", item, methods=["GET"])
    app.router.routes.insert(0, app.router.routes.pop())  # ahead of the dashboard's catch-all
    try:
        with meter.installed(asyncio.get_running_loop()):
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
                started = utc_now()
                for index in range(3):
                    assert (await client.get("/api/hooks/ingest-stats")).status_code == 200
                    assert (await client.get(f"/api/meter-probe/item-{index}")).status_code == 200
                opened = hour.label
                hour.label = "2026-12-21T11"  # the hour ends; the next request rolls it up
                assert (await client.get("/api/hooks/ingest-stats")).status_code == 200
        rows = await repo.list_event_data_since(ledger_module.ROLLUP_EVENT, started - timedelta(minutes=1))
    finally:
        await get_engine(database_url).dispose()
    matching = [data for _at, data in rows if data["bucket"] == opened]
    assert len(matching) == 1, rows
    (data,) = matching
    cpu = data[ledger_module.CPU]
    assert cpu["keys"]["request GET /api/hooks/ingest-stats"]["n"] == 3
    probe = cpu["keys"]["request GET /api/meter-probe/{item_id}"]
    assert probe["n"] == 3 and probe["loop_ms"] >= ms(3 * SPIN) * 0.9
    assert data["counts"]["GET /api/hooks/ingest-stats|hook-or-mcp"] == 3
    assert cpu["process_ms"] >= cpu["loop_ms"] >= sum(values["loop_ms"] for values in cpu["keys"].values())


async def test_the_api_lifespan_meters_the_process_while_it_serves(monkeypatch):
    from contextlib import asynccontextmanager

    from aiteam.api import app as app_module

    served = []

    @asynccontextmanager
    async def service(_app):
        served.append(app_module.cpu_meter.active)
        yield {}

    monkeypatch.setattr(app_module, "_service_lifespan", service)
    async with app_module.lifespan(FastAPI()):
        assert app_module.cpu_meter.active
    assert served == [True]
    assert not app_module.cpu_meter.active


def test_the_metered_executor_keeps_asyncios_thread_names():
    executor = cpu_meter_module._MeteredExecutor()
    try:
        assert executor.submit(lambda: 1).result() == 1
        assert executor._thread_name_prefix == "asyncio"
    finally:
        executor.shutdown()
