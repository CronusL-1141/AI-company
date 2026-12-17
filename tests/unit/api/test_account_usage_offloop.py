"""Regression: neither the account page nor the pricing of usage may freeze the API as the journal grows.

2026-09-29 incident (task 551aee38). The account page and each monitor round read a
whole history of JSON payloads on the event loop; the loop stood still for 2-19 s and
hook POSTs stalled. A busy week fills the journal with tens of thousands of responses:
the recorder prices each once, in small batches, and the page adds the amounts up.

Harness: a temporary SQLite file holding a window large enough that pricing it takes a
good fraction of a second, and an in-process probe (an asyncio task on the same loop)
around a recorder tick that prices all of it, and feeds the usage ledger as the API's
does, and around the page's request, served in process over ASGI. Both the loop and
what the window costs to price are measured in their thread's own CPU time: the loop's
is what it computes without giving others a turn, and a machine busy with something
else adds nothing to it.
"""

from __future__ import annotations

import asyncio
import gc
import sqlite3
import time
from contextlib import closing
from datetime import timedelta

import httpx
import pytest

from aiteam.clock import utc_now
from aiteam.services.codex_usage_charges import charge_responses
from aiteam.services.pricing import load_catalog
from aiteam.storage.engine_pool import engine_pool
from aiteam.types import CodexUsageObservation, PricingCatalogPeriod

from .._codex_plan import (
    WEEK,
    WEEK_MS,
    account_key,
    app_with,
    make_home,
    new_database,
    new_recorder,
    observe,
    served,
    session,
    write,
)

RESPONSES = 12_000
KEY = account_key("busy")


async def _longest_turn_during(call):
    """Run ``call()`` on this loop; return the most the loop computed between two turns of others, and the result.

    Without garbage collection: a full one runs on whichever thread allocates next, and
    takes as long as everything the test process holds, not what this code computes.
    """
    stop = asyncio.Event()

    async def probe() -> float:
        longest = 0.0
        while not stop.is_set():
            before = time.thread_time()
            await asyncio.sleep(0.005)
            longest = max(longest, time.thread_time() - before)
        return longest

    gc.disable()
    turns = asyncio.create_task(probe())
    try:
        await asyncio.sleep(0.02)
        result = await call()
    finally:
        stop.set()
        longest = await turns
        gc.enable()
    return longest, result


def _cost_to_price(database) -> float:
    """Calibration: what pricing the window from the journal computes when it is done in one go."""
    started = time.thread_time()
    with closing(sqlite3.connect(database)) as connection:
        facts = [CodexUsageObservation.model_validate_json(payload) for payload, in connection.execute(
            "SELECT payload FROM codex_usage_observations WHERE kind = 'ledger'")]
    charges = charge_responses(
        facts, [PricingCatalogPeriod(in_use_from=utc_now(), catalog=load_catalog())], {})
    assert len(charges) == RESPONSES
    return time.thread_time() - started


async def test_pricing_a_busy_window_and_reading_it_do_not_block_the_loop(tmp_path, caplog):
    database = tmp_path / "page.sqlite"
    url = f"sqlite+aiosqlite:///{database}"
    await new_database(url)
    home = make_home(tmp_path / ".codex")
    now = utc_now().replace(microsecond=0)
    resets_at, began = now - timedelta(days=2) + WEEK, now - timedelta(hours=12)
    write(home / "sessions" / "busy.jsonl", session("busy", began), *(
        served(f"response-{index}", began + timedelta(seconds=index + 1), resets_at, thread="busy")
        for index in range(RESPONSES)))
    recorder = new_recorder(url, home, seconds=120)
    app = app_with(url, recorder)
    detail = f"/api/account-usage/{KEY}"
    try:
        await recorder.run_once()
        with closing(sqlite3.connect(database)) as connection, connection:  # recorded, not priced yet
            connection.execute("UPDATE codex_usage_charges SET status = 'awaiting'")
        turn, result = await _longest_turn_during(recorder.run_once)
        assert (result["bytes_read"], result["responses_priced"]) == (0, RESPONSES)
        assert result["bucket_facts_projected"] > 0 and "projection not started" not in caplog.text
        whole = await asyncio.to_thread(_cost_to_price, database)
        bound = 0.25 * whole
        assert turn < bound, (f"pricing held the loop {turn * 1000:.0f}ms; pricing the window in one go "
                              f"costs {whole * 1000:.0f}ms")
        await observe(url, KEY, 40, resets_at)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Warm-up outside the measured window: FastAPI builds a route's state on
            # its first match, which would otherwise be measured here.
            assert (await client.get(f"/api/account-usage/{'f' * 64}")).status_code == 404
            for reading in ("first", "refresh"):
                turn, response = await _longest_turn_during(lambda: client.get(detail))
                assert response.status_code == 200, response.text[:300]
                (estimate,) = response.json()["data"]["pricing_plan_estimates"]
                assert (estimate["status"], estimate["priced_request_count"]) == ("estimated", RESPONSES)
                assert estimate["window_duration_ms"] == WEEK_MS
                assert turn < bound, f"{reading} read held the loop {turn * 1000:.0f}ms (bound {bound * 1000:.0f})"
    finally:
        await recorder.stop()
        await engine_pool.get_engine(url).dispose()


@pytest.fixture(autouse=True)
def _packaged_catalog(monkeypatch):
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
