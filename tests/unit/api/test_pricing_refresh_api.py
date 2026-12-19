"""The overview and account reads start price checks. The status route is read-only.

The app runs the real application lifespan (its dependencies stubbed), so every test
ends through the API's own shutdown hook. The table is served from a saved slice of
LiteLLM's real one on an ephemeral local port; nothing reaches the network.
"""

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from decimal import Decimal
from functools import partial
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
from aiteam.api.routes import pricing_usage, system
from aiteam.clock import parse_utc, utc_now
from aiteam.services import codex_usage_pricer, pricing_refresh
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
OVERVIEW = "/api/pricing/usage-series?grain=day&span=365"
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
        for router in (routes.router, pricing_routes.router, pricing_usage.router, system.router):
            app.include_router(router)
        app.dependency_overrides[routes.get_account_repository] = lambda: repository
        app.dependency_overrides[pricing_usage.get_repository] = lambda: repository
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
        task = pricing_refresh._current()
        if task is not None:
            await asyncio.wait({task})

    connected.portal.call(wait)


@pytest.fixture
def table_server(monkeypatch):
    """LiteLLM's table on an ephemeral loopback port; proxies are bypassed for it."""

    server_state = SimpleNamespace(calls=0, body=TABLE)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the http.server hook name
            server_state.calls += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(server_state.body)))
            self.end_headers()
            self.wfile.write(server_state.body)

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
    yield server_state
    server.shutdown()
    server.server_close()


def test_status_shows_both_catalogs_without_an_account_or_a_download(serve, table_server, monkeypatch):
    with serve() as (connected, state):
        status = connected.get(STATUS).json()["data"]
        assert status["configured"] is False and "enabled" not in status
        assert status["codex_catalog"]["version"] == bundled_catalog().version
        assert status["claude_catalog"]["version"] == "anthropic-2026-12-16"
        for key in ("codex_catalog", "claude_catalog"):
            assert status[key]["origin"] == "bundled" and status[key]["verified_at"]
        configured = state.data / "selected.json"
        configured.write_text(bundled_catalog().model_dump_json())
        monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(configured))
        selected = connected.get(STATUS).json()["data"]
        assert selected["configured"] and selected["codex_catalog"]["origin"] == "env"
        assert selected["claude_catalog"] == status["claude_catalog"]
        configured.unlink()
        unreadable = connected.get(STATUS).json()["data"]
        assert unreadable["configured"] and unreadable["codex_catalog"] is None
        assert unreadable["claude_catalog"] == status["claude_catalog"]
        assert str(configured) not in json.dumps(unreadable)
        assert table_server.calls == 0


def test_overview_checks_both_catalogs_on_first_read_and_again_after_one_day(serve, table_server, monkeypatch):
    sample = Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "anthropic_sample.json"
    table_server.body = json.dumps(json.loads(TABLE) | json.loads(sample.read_bytes())).encode()
    clock = [utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])
    with serve() as (connected, state):
        def read():
            response = connected.get(OVERVIEW)
            assert response.status_code == 200, response.text
            finish_refresh(connected)
            return connected.get(STATUS).json()["data"]

        first = read()
        assert table_server.calls == 1
        assert first["last_attempt"]["outcome"] == first["claude_last_attempt"]["outcome"] == "updated"
        assert first["last_success_at"] and first["claude_last_success_at"]
        for key in ("codex_catalog", "claude_catalog"):
            assert first[key]["version"].startswith("litellm-") and first[key]["origin"] == "local"
        clock[0] += timedelta(hours=24, microseconds=-1)
        assert read() == first and table_server.calls == 1
        clock[0] += timedelta(microseconds=1)
        next_day = read()
        assert table_server.calls == 2
        assert next_day["last_attempt"]["outcome"] == next_day["claude_last_attempt"]["outcome"] == "unchanged"
        assert next_day["claude_last_success_at"] != first["claude_last_success_at"]

        saved = json.loads((state.data / "pricing" / "fetch-state.json").read_bytes())
        assert set(saved) == {"last_attempt", "last_success_at"}


def test_the_same_table_a_day_later_moves_only_the_check_dates_and_what_is_used_then_carries_them(
    serve, table_server, monkeypatch,
):
    """The daily check as a user meets it: an old model priced after the first read's update needs no
    price review; the next day's identical table keeps both versions and the history (one catalog on
    the plan page) and moves both check dates, which what is priced from then on carries."""
    sample = Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "anthropic_sample.json"
    table_server.body = json.dumps(json.loads(TABLE) | json.loads(sample.read_bytes())).encode()
    refresh_clock = [utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: refresh_clock[0])
    # The pricer dates the catalogs it notes; each comes into use well before the requests made under it.
    now = utc_now().replace(microsecond=0)
    pricer_clock = [now - timedelta(hours=3)]
    monkeypatch.setattr(codex_usage_pricer, "utc_now", lambda: pricer_clock[0])
    resets = now + WEEK - timedelta(hours=4)
    with serve() as (connected, state):
        log = write(state.home / "sessions" / "old-model.jsonl", session("old", now - timedelta(hours=4)))
        connected.portal.call(partial(observe, at=now - timedelta(hours=3, minutes=30)), state.url, KEY, 1, resets)

        def read_once_a_check_ran():
            assert connected.get(PAGE).status_code == 200
            finish_refresh(connected)
            pricer_clock[0] += timedelta(hours=1)
            connected.portal.call(state.recorder.run_once)  # notes what the check left in use
            return connected.get(STATUS).json()["data"]

        first = read_once_a_check_ran()  # the first read updates both from the bundled catalogs
        assert first["last_attempt"]["outcome"] == first["claude_last_attempt"]["outcome"] == "updated"
        write(log, served("before", now - timedelta(minutes=90), resets, thread="old", model="gpt-5.5"))
        connected.portal.call(state.recorder.run_once)

        refresh_clock[0] += timedelta(days=1)
        second = read_once_a_check_ran()
        assert table_server.calls == 2
        assert second["last_attempt"]["outcome"] == second["claude_last_attempt"]["outcome"] == "unchanged"
        for key in ("codex_catalog", "claude_catalog"):
            assert second[key]["version"] == first[key]["version"], key
            assert parse_utc(second[key]["verified_at"]) > parse_utc(first[key]["verified_at"]), key
        write(log, served("after", now - timedelta(minutes=30), resets, thread="old", model="gpt-5.5"))
        connected.portal.call(state.recorder.run_once)
        connected.portal.call(observe, state.url, KEY, 2, resets)
        (estimate,) = connected.get(PAGE).json()["data"]["pricing_plan_estimates"]

        assert [(used["version"], used["request_count"]) for used in estimate["price_catalogs"]] == [
            (first["codex_catalog"]["version"], 2)]
        (signal,) = estimate["price_verification"]
        # The table confirms the bundled gpt-5.5 rates: they stay the ones a person verified, checked now.
        assert (signal["model"], signal["status"], signal["verification"], signal["missing_price"]) == (
            "gpt-5.5", "fresh", "manual", False)

    database = state.url.removeprefix("sqlite+aiosqlite:///")
    with sqlite3.connect(database) as db:
        periods = [version for (version,) in db.execute(
            "SELECT version FROM pricing_catalog_periods ORDER BY in_use_from")]
        stamps = dict(db.execute("SELECT response_id, rate_verified_at FROM codex_usage_charges"))
    assert periods == [bundled_catalog().version, first["codex_catalog"]["version"]]
    assert {key: parse_utc(value) for key, value in stamps.items()} == {
        "before": parse_utc(first["codex_catalog"]["verified_at"]),
        "after": parse_utc(second["codex_catalog"]["verified_at"])}


def test_a_claude_gap_retries_at_six_hours_and_keeps_each_providers_last_success(serve, table_server, monkeypatch):
    from aiteam.storage.connection import get_session
    from aiteam.storage.models import UsageTimeBucketModel
    from aiteam.usage_tally import bucket_of

    clock = [utc_now()]
    monkeypatch.setattr(pricing_refresh, "utc_now", lambda: clock[0])

    async def gap(url):
        async with get_session(url) as session:
            session.add(UsageTimeBucketModel(
                source_id="new", bucket_epoch=bucket_of(utc_now()), harness="claude-code", model="claude-example",
                input_tokens=5, cache_creation_tokens=0, cache_read_tokens=0, output_tokens=8, service_tier="",
                requests=1, measured_at=utc_now(),
            ))

    with serve() as (connected, state):
        connected.portal.call(gap, state.url)

        def read():
            response = connected.get(OVERVIEW)
            assert response.status_code == 200 and response.json()["data"]["unpriced"][0]["model"] == "claude-example"
            finish_refresh(connected)
            return connected.get(STATUS).json()["data"]

        original = read()
        assert original["last_attempt"]["outcome"] == "updated"
        assert original["claude_last_attempt"]["outcome"] == "failed"
        table_server.body = (Path(__file__).parents[2] / "fixtures/litellm/anthropic_sample.json").read_bytes()
        clock[0] += timedelta(hours=6, microseconds=-1)
        assert read() == original and table_server.calls == 1
        clock[0] += timedelta(microseconds=1)
        retry = read()
        assert table_server.calls == 2
        assert retry["last_attempt"]["outcome"] == "failed"
        assert retry["last_success_at"] == original["last_success_at"]
        assert retry["claude_last_attempt"]["outcome"] == "updated"
        assert retry["claude_last_success_at"]
        table_server.body = b"not json"
        clock[0] += timedelta(hours=6)
        broken = read()
        assert table_server.calls == 3
        assert broken["last_attempt"]["error"] == broken["claude_last_attempt"]["error"] == "structure"
        assert broken["last_success_at"] == retry["last_success_at"]
        assert broken["claude_last_success_at"] == retry["claude_last_success_at"]
        clock[0] += timedelta(days=2)
        monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(state.data / "configured.json"))
        configured = read()
        assert configured["configured"] and configured["codex_catalog"] is None
        assert configured["last_attempt"] == broken["last_attempt"] and table_server.calls == 3


def test_a_missing_price_on_the_page_refreshes_the_catalog_and_the_recorder_prices_it_then(serve, table_server):
    with serve() as (connected, state):
        use_a_model_the_catalog_lacks(connected, state)
        first = connected.get(PAGE)
        assert first.status_code == 200, first.text
        (before,) = first.json()["data"]["pricing_plan_estimates"]
        assert before["unpriced_models"] == ["gpt-6-luna"] and before["estimated_total_usd"] is None
        bundled = first.json()["data"]["price_catalog"]
        assert (bundled["origin"], bundled["verification"], bundled["version"]) == (
            "bundled", "manual", bundled_catalog().version)
        finish_refresh(connected)  # the real one-shot child downloads, checks and writes the catalog

        status = connected.get(STATUS).json()["data"]
        assert set(status) == {"last_attempt", "last_success_at",
                               "claude_last_attempt", "claude_last_success_at",
                               "configured", "codex_catalog", "claude_catalog"}
        # This saved price table only lists OpenAI models. Claude must report its own failure.
        assert status["claude_last_attempt"]["error"] == "structure"
        assert status["claude_last_attempt"]["started_at"] == status["last_attempt"]["started_at"]
        assert status["claude_last_success_at"] is None
        assert status["last_attempt"]["outcome"] == "updated" and status["last_attempt"]["error"] is None
        assert status["last_success_at"] and (state.data / "pricing" / "openai_pricing.json").is_file()
        connected.portal.call(state.recorder.run_once)  # its next round, within seconds in the API
        after_page = connected.get(PAGE).json()["data"]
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
    """Capturing a quota sample does not ask for a catalog check."""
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
        assert connected.get(PAGE).status_code == 200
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
            failure = pricing_refresh._reply("failed", error="timeout")
            return {"codex": failure, "claude": failure}

    monkeypatch.setattr(pricing_refresh, "_start_child", Hanging().start)
    with serve() as (connected, state):
        use_a_model_the_catalog_lacks(connected, state)
        started = time.monotonic()
        response = connected.get(PAGE)
        answered_while_hanging = not returned.is_set()
        elapsed = time.monotonic() - started
        release.set()
        assert response.status_code == 200, response.text
        assert answered_while_hanging, f"the read waited {elapsed:.1f}s for the refresh"
        assert entered.wait(timeout=60)  # the refresh did start
        finish_refresh(connected)
        assert connected.get(STATUS).json()["data"]["last_attempt"]["error"] == "timeout"


def test_previous_opt_out_no_longer_stops_updates_and_the_status_endpoint_is_read_only(serve, table_server):
    with serve() as (connected, state):
        file = state.data / "pricing" / "fetch-state.json"
        file.parent.mkdir()
        file.write_text('{"enabled":false,"last_attempt":null,"last_success_at":null}')
        assert connected.get(OVERVIEW).status_code == 200
        finish_refresh(connected)
        assert table_server.calls == 1
        status = connected.get(STATUS).json()["data"]
        assert "enabled" not in status and "enabled" not in json.loads(file.read_bytes())
        assert status["last_attempt"]["outcome"] == "updated"
        assert connected.put(STATUS, json={"enabled": False}).status_code == 405
        assert connected.get(STATUS).json()["data"] == status


def test_quote_still_rejects_duplicate_request_keys(serve):
    with serve() as (connected, _):
        quote = connected.post("/api/pricing/quote", content='{"requests": [], "requests": []}',
                               headers={"Content-Type": "application/json"})
        assert quote.status_code == 422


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
    assert connected.get(PAGE).status_code == 200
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
