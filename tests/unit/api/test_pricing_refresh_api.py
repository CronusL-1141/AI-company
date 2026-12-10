"""The account page starts the price catalog refresh; the pricing routes show and switch it.

The app runs the real application lifespan (its dependencies stubbed), so every test
ends through the API's own shutdown hook. The table is served from a saved slice of
LiteLLM's real one on an ephemeral local port; nothing reaches the network.
"""

import asyncio
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiteam import one_shot_child
from aiteam.api import app as app_module
from aiteam.api import deps, request_ledger
from aiteam.api.routes import account_usage as routes
from aiteam.api.routes import pricing as pricing_routes
from aiteam.api.routes import system
from aiteam.services import pricing_refresh
from aiteam.services.pricing import bundled_catalog, load_catalog
from aiteam.storage import account_monitor as monitor_storage
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import close_db

from .._child_probes import exists
from .._plan_pricing_fixtures import BASE, KEY, account, entry, price_snapshot, quota

TABLE = (Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "model_prices_sample.json").read_bytes()
REAL_START = pricing_refresh._start_child
PAGE = f"/api/account-usage/{KEY}"
STATUS = "/api/pricing/auto-update"
# The refresh child only sleeps, ending by itself long after any test's deadline; other
# children (the account page's repricing) run as they would.
SLEEPER = (
    "import importlib, sys, time; sys.path.insert(0, sys.argv[1]); "
    f"time.sleep(20) if sys.argv[2] == {pricing_refresh.__name__!r} "
    "else importlib.import_module(sys.argv[2]).child_main()"
)


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Serve the account and pricing routes under the real application lifespan.

    ``serve()`` is a context manager yielding (client, state); its exit is the API's
    lifespan exit. ``state.at_cleanup`` runs inside that exit, after the background
    work stopped and before the dependencies are cleaned up.
    """
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
    state = SimpleNamespace(now=BASE, previous_at=BASE, previous_usd=Decimal(0), entries=[], percent=20,
                            complete=True, data=data, price_catalog=None, at_cleanup=None)
    repository = AccountUsageRepository(f"sqlite+aiosqlite:///{tmp_path / 'prices.sqlite'}")
    monkeypatch.setattr(routes, "utc_now", lambda: state.now)
    monkeypatch.setattr(monitor_storage, "utc_now", lambda: state.now)

    async def capture(*, repository=None):
        value = price_snapshot(
            str(uuid4()), at=state.now, start=state.previous_at, previous_usd=state.previous_usd,
            entries=state.entries, percent=state.percent, complete=state.complete, price_catalog=state.price_catalog,
        )
        state.previous_at, state.previous_usd = state.now, value.activity_usd
        return account(), [quota(value)], [], [value]

    async def initialize(app):
        await repository.init_db()
        await MonitorRepository(repository._db_url).init_db()

    async def cleanup():
        if state.at_cleanup is not None:
            await state.at_cleanup()
        await close_db()

    @asynccontextmanager
    async def no_account_monitor(app, db_url):
        yield

    monkeypatch.setattr(routes, "capture_account", capture)
    monkeypatch.setattr(app_module, "init_dependencies", initialize)
    monkeypatch.setattr(app_module, "cleanup_dependencies", cleanup)
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    monkeypatch.setattr(app_module, "account_monitor_lifespan", no_account_monitor)

    @contextmanager
    def served():
        app = FastAPI(lifespan=app_module._application_lifespan)
        for router in (routes.router, pricing_routes.router, system.router):
            app.include_router(router)
        app.dependency_overrides[routes.get_account_repository] = lambda: repository
        with TestClient(app) as connected:
            yield connected, state

    return served


def capture_a_model_the_catalog_lacks(connected, state):
    """Two samples: the second has one gpt-6-luna request, which neither its catalog nor the bundled one prices."""
    assert connected.post("/api/account-usage/capture", json={}).status_code == 200
    state.now += timedelta(seconds=1)
    state.entries, state.percent, state.complete = [entry("luna", model="gpt-6-luna")], 21, False
    assert connected.post("/api/account-usage/capture", json={}).status_code == 200


def finish_refresh(connected):
    async def wait():
        refresher = pricing_refresh._current()
        if refresher is not None and refresher.task is not None:
            await asyncio.wait({refresher.task})

    connected.portal.call(wait)


@pytest.fixture
def table_server(monkeypatch):
    """LiteLLM's table on an ephemeral loopback port; proxies are bypassed for it."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the http.server hook name
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(TABLE)))
            self.end_headers()
            self.wfile.write(TABLE)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    host, port = server.server_address
    monkeypatch.setattr(pricing_refresh, "TABLE_URL", f"http://{host}:{port}/model_prices_and_context_window.json")
    monkeypatch.setattr(pricing_refresh, "_start_child", REAL_START)
    yield
    server.shutdown()
    server.server_close()


def test_a_missing_price_on_the_page_refreshes_the_catalog_and_the_next_read_prices_it(serve, table_server):
    with serve() as (connected, state):
        capture_a_model_the_catalog_lacks(connected, state)
        first = connected.get(PAGE, params={"include_pricing": "false"})
        assert first.status_code == 200, first.text
        (before,) = first.json()["data"]["pricing_plan_estimates"]
        assert before["unpriced_models"] == ["gpt-6-luna"] and before["repriced_request_count"] == 0
        bundled = first.json()["data"]["price_catalog"]
        assert (bundled["origin"], bundled["verification"], bundled["version"]) == (
            "bundled", "manual", bundled_catalog().version)
        finish_refresh(connected)  # the real one-shot child downloads, checks and writes the catalog

        status = connected.get(STATUS).json()["data"]
        assert set(status) == {"enabled", "last_attempt", "last_success_at"}  # the switch and the attempt only
        assert status["last_attempt"]["outcome"] == "updated" and status["last_attempt"]["error"] is None
        assert status["last_success_at"] and (state.data / "pricing" / "openai_pricing.json").is_file()
        after_page = connected.get(PAGE, params={"include_pricing": "false"}).json()["data"]
        (after,) = after_page["pricing_plan_estimates"]
        catalog = after_page["price_catalog"]
        assert (catalog["origin"], catalog["verification"]) == ("local", "fetched")
        assert catalog["version"].startswith("litellm-") and catalog["version"] == load_catalog().version
        # One read, one catalog: the version the page shows is the one that repriced.
        assert after["unpriced_models"] == [] and after["repriced_request_count"] == 1
        assert after["repricing_catalog_version"] == catalog["version"]
        # 1000 input (200 cached, 300 written), 100 output at 0.1 / 0.01 / 0.125 / 0.5 per million.
        assert Decimal(after["repriced_usd"]) == Decimal("0.0001395")

        # A sample priced at the fetched catalog is stored and read back saying so.
        state.price_catalog, state.now = load_catalog(), state.now + timedelta(seconds=1)
        state.entries, state.percent = [entry("luna-2", model="gpt-6-luna")], 22
        assert connected.post("/api/account-usage/capture", json={}).status_code == 200
        (latest,) = connected.get(PAGE, params={"include_pricing": "false"}).json()["data"]["pricing_plan_estimates"]
        (signal,) = latest["price_verification"]
        assert (signal["model"], signal["verification"]) == ("gpt-6-luna", "fetched")


def test_a_hanging_refresh_does_not_hold_up_the_read_that_started_it(serve, monkeypatch):
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    class Hanging:
        @asynccontextmanager
        async def start(self):
            yield self

        async def reply(self, request, keys, *, timeout):
            entered.set()
            await asyncio.to_thread(release.wait, 20)
            returned.set()
            return pricing_refresh._reply("failed", error="timeout")  # as the child writes it

    monkeypatch.setattr(pricing_refresh, "_start_child", Hanging().start)
    with serve() as (connected, state):
        capture_a_model_the_catalog_lacks(connected, state)
        started = time.monotonic()
        response = connected.get(PAGE, params={"include_pricing": "false"})
        answered_while_hanging = not returned.is_set()
        elapsed = time.monotonic() - started
        release.set()
        assert response.status_code == 200, response.text
        assert answered_while_hanging, f"the read waited {elapsed:.1f}s for the refresh"
        assert entered.wait(timeout=60)  # the refresh did start
        finish_refresh(connected)
        assert connected.get(STATUS).json()["data"]["last_attempt"]["error"] == "timeout"


def test_the_switch_persists_and_stops_the_refresh(serve, monkeypatch):
    starts = []

    @asynccontextmanager
    async def counted():
        starts.append(1)
        raise AssertionError("no child may start with the switch off")
        yield  # pragma: no cover

    monkeypatch.setattr(pricing_refresh, "_start_child", counted)
    with serve() as (connected, state):
        status = connected.get(STATUS).json()["data"]
        assert status == {"enabled": True, "last_attempt": None, "last_success_at": None}
        switched = connected.put(STATUS, json={"enabled": False})
        assert switched.status_code == 200 and switched.json()["data"]["enabled"] is False
        assert pricing_refresh.read_state().enabled is False  # stored, not only answered
        capture_a_model_the_catalog_lacks(connected, state)
        assert connected.get(PAGE, params={"include_pricing": "false"}).status_code == 200
        finish_refresh(connected)
        assert starts == [] and connected.get(STATUS).json()["data"]["last_attempt"] is None


@pytest.mark.parametrize("body", [
    '{"enabled": "no"}', '{"enabled": 0}', '{"enabled": null}', "{}",
    '{"enabled": false, "force": true}', '{"enabled": true, "enabled": false}',
], ids=["text", "number", "null", "missing", "extra-field", "repeated"])
def test_the_switch_takes_one_strict_boolean_and_nothing_else(serve, body):
    """Review finding 7: an extra field and a repeated ``enabled`` (the last one won) were accepted."""
    with serve() as (connected, state):
        refused = connected.put(STATUS, content=body, headers={"Content-Type": "application/json"})
        assert refused.status_code == 422, refused.text
        assert pricing_refresh.read_state().enabled is True  # nothing saved
    if body.count('"enabled"') == 2:  # as the quote route answers a repeated key
        with serve() as (connected, state):
            quote = connected.post("/api/pricing/quote", content='{"requests": [], "requests": []}',
                                   headers={"Content-Type": "application/json"})
            assert quote.status_code == refused.status_code


def test_a_corrupt_local_catalog_reads_as_the_bundled_one_without_503(serve):
    with serve() as (connected, state):
        (state.data / "pricing").mkdir()
        (state.data / "pricing" / "openai_pricing.json").write_text("{ half a catalog")
        capture_a_model_the_catalog_lacks(connected, state)
        page = connected.get(PAGE)
        assert page.status_code == 200, page.text
        catalog = page.json()["data"]["price_catalog"]
        assert (catalog["origin"], catalog["local_problem"]) == ("bundled", "invalid")
        finish_refresh(connected)


def test_an_unreadable_configured_catalog_reads_as_no_catalog(serve, monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(tmp_path / "removed.json"))
    with serve() as (connected, state):
        capture_a_model_the_catalog_lacks(connected, state)
        page = connected.get(PAGE)
        assert page.status_code == 200 and page.json()["data"]["price_catalog"] is None


# ---------------------------------------------------------------- the API owns the refresh child


@pytest.fixture
def sleeper(monkeypatch):
    """Refreshes start a real child that only sleeps; ``pids`` and ``started`` say when it runs."""
    monkeypatch.setattr(one_shot_child, "_BOOT", SLEEPER)
    started = SimpleNamespace(pids=[], event=threading.Event())

    @asynccontextmanager
    async def recorded():
        async with REAL_START() as child:
            started.pids.append(child.pid)
            started.event.set()
            yield child

    monkeypatch.setattr(pricing_refresh, "_start_child", recorded)
    return started


def gone(pid, within=5.0):
    """Whether ``pid`` no longer exists within ``within`` seconds."""
    deadline = time.monotonic() + within
    while exists(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def start_a_slow_refresh(connected, state, sleeper):
    capture_a_model_the_catalog_lacks(connected, state)
    assert connected.get(PAGE, params={"include_pricing": "false"}).status_code == 200
    assert sleeper.event.wait(timeout=30), "the refresh child did not start"
    (pid,) = sleeper.pids
    return pid


def test_the_lifespan_exit_kills_the_refresh_child(serve, sleeper):
    """Review finding 1: the exit cancelled the refresh task but not its child, and waited for the worker thread."""
    found = []
    with serve() as (connected, state):
        pid = start_a_slow_refresh(connected, state, sleeper)

        async def look():  # inside the lifespan exit, before the event loop closes
            found.append(await asyncio.to_thread(gone, pid))

        state.at_cleanup = look
        leaving = time.monotonic()
    assert found == [True], "the child was still running when the lifespan exit finished its background work"
    assert time.monotonic() - leaving < 5, "the client's exit waited for the child"


def test_the_http_shutdown_kills_the_refresh_child_before_the_process_exits(serve, sleeper, monkeypatch):
    exited, found = threading.Event(), []

    def os_exit(code):  # the moment the process would end: the child must be gone already
        found.append((not exists(pid), time.monotonic() - asked))
        exited.set()

    monkeypatch.setattr(system, "RESPONSE_FLUSH_SECONDS", 0.0)
    monkeypatch.setattr(system, "_wal_checkpoint_best_effort", lambda: None)
    monkeypatch.setattr(system.os, "_exit", os_exit)
    monkeypatch.setattr(deps, "_hook_translator", None)
    monkeypatch.setattr(deps, "_repository", None)
    monkeypatch.setattr(request_ledger.request_ledger, "flush_all", lambda: asyncio.sleep(0))
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_ENABLED", "0")
    with serve() as (connected, state):
        pid = start_a_slow_refresh(connected, state, sleeper)
        asked = time.monotonic()
        assert connected.post("/api/system/shutdown").status_code == 200
        assert exited.wait(timeout=30)
        leaving = time.monotonic()
    ((dead, took),) = found
    assert dead, "the child was still there when the process would have exited"
    # Its stop waits at most STOP_SECONDS; the rest of the path is stubbed to return at once.
    assert took < pricing_refresh.STOP_SECONDS + 2, f"the exit came {took:.2f}s after the shutdown was asked for"
    assert time.monotonic() - leaving < 5


def test_switching_off_kills_the_refresh_child(serve, sleeper):
    with serve() as (connected, state):
        pid = start_a_slow_refresh(connected, state, sleeper)
        switched = connected.put(STATUS, json={"enabled": False})
        assert switched.status_code == 200 and switched.json()["data"]["enabled"] is False
        assert gone(pid), "the child was still running after the switch was turned off"
        leaving = time.monotonic()
    assert time.monotonic() - leaving < 5
    attempt = pricing_refresh.read_state().last_attempt
    assert attempt is not None and attempt.outcome is None  # stopped, never finished: no outcome is invented
