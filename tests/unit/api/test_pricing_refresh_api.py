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

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiteam import one_shot_child
from aiteam.api import app as app_module
from aiteam.api import deps, request_ledger
from aiteam.api.routes import account_usage as routes
from aiteam.api.routes import pricing as pricing_routes
from aiteam.api.routes import system
from aiteam.clock import utc_now
from aiteam.services import pricing_refresh
from aiteam.services.pricing import bundled_catalog, load_catalog
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import close_db
from aiteam.types import PricingAccount, PricingQuotaSnapshot

from .._child_probes import exists
from .._codex_plan import (
    WEEK,
    WEEK_MS,
    account_key,
    make_home,
    new_database,
    new_recorder,
    observe,
    served,
    session,
    write,
)

TABLE = (Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "model_prices_sample.json").read_bytes()
REAL_START = pricing_refresh._start_child
KEY = account_key("refresh")
PAGE = f"/api/account-usage/{KEY}"
STATUS = "/api/pricing/auto-update"
# The refresh child only sleeps, ending by itself long after any test's deadline.
SLEEPER = "import time; time.sleep(20)"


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
    repository = AccountUsageRepository(f"sqlite+aiosqlite:///{tmp_path / 'prices.sqlite'}")
    state = SimpleNamespace(data=data, at_cleanup=None, url=repository.db_url, home=make_home(tmp_path / ".codex"))

    async def initialize(app):
        await new_database(repository.db_url)
        await MonitorRepository(repository.db_url).init_db()

    async def cleanup():
        if state.at_cleanup is not None:
            await state.at_cleanup()
        await close_db()

    @asynccontextmanager
    async def no_account_monitor(app, db_url):
        state.recorder = app.state.codex_usage_recorder = new_recorder(repository.db_url, state.home)
        yield
        await state.recorder.stop()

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


def use_a_model_the_catalog_lacks(connected, state):
    """One observed window whose only recorded request is of gpt-6-luna, which the bundled catalog lacks."""
    now = utc_now().replace(microsecond=0)
    write(state.home / "sessions" / "luna.jsonl", session("luna", now - timedelta(hours=1)),
          served("luna", now - timedelta(minutes=30), now + WEEK - timedelta(hours=2), thread="luna",
                 model="gpt-6-luna"))
    connected.portal.call(observe, state.url, KEY, 21, now + WEEK - timedelta(hours=2))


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


def test_a_missing_price_on_the_page_refreshes_the_catalog_and_the_recorder_prices_it_then(serve, table_server):
    with serve() as (connected, state):
        use_a_model_the_catalog_lacks(connected, state)
        first = connected.get(PAGE, params={"include_pricing": "false"})
        assert first.status_code == 200, first.text
        (before,) = first.json()["data"]["pricing_plan_estimates"]
        assert before["unpriced_models"] == ["gpt-6-luna"] and before["estimated_total_usd"] is None
        bundled = first.json()["data"]["price_catalog"]
        assert (bundled["origin"], bundled["verification"], bundled["version"]) == (
            "bundled", "manual", bundled_catalog().version)
        finish_refresh(connected)  # the real one-shot child downloads, checks and writes the catalog

        status = connected.get(STATUS).json()["data"]
        assert set(status) == {"enabled", "last_attempt", "last_success_at"}  # the switch and the attempt only
        assert status["last_attempt"]["outcome"] == "updated" and status["last_attempt"]["error"] is None
        assert status["last_success_at"] and (state.data / "pricing" / "openai_pricing.json").is_file()
        connected.portal.call(state.recorder.run_once)  # its next round, within seconds in the API
        after_page = connected.get(PAGE, params={"include_pricing": "false"}).json()["data"]
        (after,) = after_page["pricing_plan_estimates"]
        catalog = after_page["price_catalog"]
        assert (catalog["origin"], catalog["verification"]) == ("local", "fetched")
        assert catalog["version"].startswith("litellm-") and catalog["version"] == load_catalog().version
        assert after["unpriced_models"] == [] and after["priced_request_count"] == 1
        assert [item["version"] for item in after["price_catalogs"]] == [catalog["version"]]
        assert Decimal(after["delta_usd"]) == Decimal("0.0001")  # 1000 input at 0.1 per million
        (signal,) = after["price_verification"]
        assert (signal["model"], signal["verification"]) == ("gpt-6-luna", "fetched")


def test_a_manual_capture_reads_the_quota_and_asks_for_no_refresh(serve, monkeypatch):
    """Only the account page asks for one (docs/pricing-auto-maintenance-design.md section 6)."""
    asked = []
    monkeypatch.setattr(pricing_refresh, "request_refresh", lambda choice, models, *, now: asked.append(list(models)))

    async def capture():
        now = utc_now()
        return (PricingAccount(account_key=KEY, label="refresh", created_at=now), [PricingQuotaSnapshot(
            snapshot_id="captured", account_key=KEY, limit_id="codex", window_duration_ms=WEEK_MS, observed_at=now,
            resets_at=now + WEEK, used_percent=1, source="codex_app_server")], [])

    monkeypatch.setattr(routes, "capture_local_plan", capture)
    with serve() as (connected, state):
        use_a_model_the_catalog_lacks(connected, state)
        captured = connected.post("/api/account-usage/capture", json={})
        assert captured.status_code == 200, captured.text
        (estimate,) = captured.json()["data"]["pricing_plan_estimates"]
        assert estimate["unpriced_models"] == ["gpt-6-luna"] and asked == []
        assert connected.get(PAGE, params={"include_pricing": "false"}).status_code == 200
        assert asked == [["gpt-6-luna"]]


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
        use_a_model_the_catalog_lacks(connected, state)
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
        use_a_model_the_catalog_lacks(connected, state)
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
        use_a_model_the_catalog_lacks(connected, state)
        page = connected.get(PAGE)
        assert page.status_code == 200, page.text
        catalog = page.json()["data"]["price_catalog"]
        assert (catalog["origin"], catalog["local_problem"]) == ("bundled", "invalid")
        finish_refresh(connected)


def test_an_unreadable_configured_catalog_reads_as_no_catalog(serve, monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(tmp_path / "removed.json"))
    with serve() as (connected, state):
        use_a_model_the_catalog_lacks(connected, state)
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
    use_a_model_the_catalog_lacks(connected, state)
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
