"""Never-priced requests priced at the current catalog when the estimate is read (task 79ba5f70).

Samples go through the production insert path; estimates are read back through a
fresh repository or the HTTP route, the repricing runs in the real one-shot child,
and nothing it does may reach the database or the sampling path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import sqlite3
import threading
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError

from aiteam.api.routes import account_usage as routes
from aiteam.services.plan_pricing import estimate_pricing_plan_capacity, fold_window, prediction_cycle_total
from aiteam.services.plan_summary import order_key
from aiteam.services.pricing import catalog_digest
from aiteam.storage import account_monitor as monitor_storage
from aiteam.storage import account_usage as storage
from aiteam.storage import plan_repricing_store, plan_summary_store
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.types import PricingCatalog, PricingPlanAnchorReset, PricingPlanSnapshot

from .._plan_history import SPARK, WEEK, history_catalog, history_variant, price_history
from .._plan_pricing_fixtures import BASE, KEY, account, catalog, entry, price_snapshot, quota, sample

NOW = BASE + timedelta(hours=1)
CURRENT = catalog("current")
EARLIER = PricingCatalog.model_validate({**CURRENT.model_dump(mode="json"), "version": "earlier", "records": [
    record for record in CURRENT.model_dump(mode="json")["records"] if record["model"] != "model-b"]})
DEARER = PricingCatalog.model_validate({**CURRENT.model_dump(mode="json"), "version": "dearer", "records": [
    {**record, "rates": {**record["rates"], "output": "999"}} if record["model"] == "model-b" else record
    for record in CURRENT.model_dump(mode="json")["records"]]})
# model-b per request (1000 input, 200 cached, 300 cache writes, 100 output tokens):
# at (10, 1, 15, 20)/M 0.0117, at the dearer output rate 999/M 0.1096; model-a at (2, .2, 3, 10)/M 0.00294.
MODEL_B, MODEL_B_DEARER, MODEL_A = Decimal("0.0117"), Decimal("0.1096"), Decimal("0.00294")


@pytest.fixture
async def repository(tmp_path):
    repo = AccountUsageRepository(f"sqlite+aiosqlite:///{tmp_path / 'repricing.sqlite'}")
    await repo.init_db()
    yield repo
    await engine_pool.get_engine(repo._db_url).dispose()


@pytest.fixture
def children(monkeypatch):
    """The repricing children started, through the real runner."""
    started = []
    real = plan_summary_store.run_child

    def counting(module, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            started.append(module)
        return real(module, *args, **kwargs)

    monkeypatch.setattr(plan_summary_store, "run_child", counting)
    return started


def snap(identifier, seconds, percent=21, entries=(), price_catalog=EARLIER, previous=None):
    at = BASE + timedelta(seconds=seconds)
    start = previous if previous is not None else at - timedelta(seconds=10)
    pricing = sample(start=start, end=at, entries=entries, price_catalog=price_catalog)
    return price_snapshot(identifier, at=at, percent=percent, pricing=pricing, start=start, binding=start)


async def save(repository, *points):
    for point in points:
        await repository.save_capture(account(), [quota(point)], pricing_plan_snapshots=[point])


def request(identifier, seconds, **changes):
    return entry(identifier, at=BASE + timedelta(seconds=seconds), **changes)


async def read(repository, price_catalog, now=NOW):
    """The codex estimate a fresh repository serves (another request, another connection)."""
    await engine_pool.get_engine(repository._db_url).dispose()
    estimates = await AccountUsageRepository(repository._db_url).pricing_plan_estimates(
        KEY, now=now, catalog=price_catalog)
    (estimate,) = [item for item in estimates if item.limit_id == "codex"]
    return estimate


def use_catalog(monkeypatch, tmp_path, price_catalog):
    """Make ``price_catalog`` the current one: the file sampling and the page read."""
    path = tmp_path / f"{price_catalog.version}.json"
    path.write_text(price_catalog.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(path))


async def page(repository) -> dict:
    """The codex estimate the account page serves (another request, batch prices skipped)."""
    await engine_pool.get_engine(repository._db_url).dispose()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_account_repository] = lambda: AccountUsageRepository(repository._db_url)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.get(f"/api/account-usage/{KEY}?include_pricing=false")
    assert reply.status_code == 200, reply.text[:300]
    (estimate,) = reply.json()["data"]["pricing_plan_estimates"]
    return estimate


def full(snapshots, price_catalog, now=NOW, anchors=()):
    (estimate,) = [item for item in estimate_pricing_plan_capacity(snapshots, now=now, anchors=anchors,
                                                                   catalog=price_catalog) if item.limit_id == "codex"]
    return estimate


def database_state(repository) -> dict:
    """Everything a read could have touched: tables, samples, summaries and the cycle ledger."""
    path = repository._db_url.removeprefix("sqlite+aiosqlite:///")
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        return {
            "tables": sorted(name for (name,) in connection.execute("SELECT name FROM sqlite_master")),
            "samples": hashlib.sha256(json.dumps(connection.execute(
                "SELECT id, payload FROM account_plan_price_snapshots ORDER BY id").fetchall()).encode()).hexdigest(),
            "summaries": connection.execute("SELECT * FROM account_plan_summaries ORDER BY 1, 2").fetchall(),
            "ledger": connection.execute("SELECT * FROM account_plan_cycle_requests ORDER BY 1, 2, 3, 4, 5").fetchall(),
        }


async def gap_history(repository):
    """One cycle: model-a priced; model-b twice unpriced (the samples' catalog lacks it)."""
    await save(repository, snap("baseline", 0, 20),
               snap("s1", 10, 21, [request("A", 5), request("B1", 6, model="model-b")]),
               snap("s2", 20, 22, [request("B2", 15, model="model-b")]))


# ---------------------------------------------------------------- T2: one definition, every entry


EVERY_MODEL = ("model-a", "model-b", SPARK, "model-x")


def _history(seed: int) -> list[PricingPlanSnapshot]:
    """Samples priced at a catalog lacking model-b and model-x, one lacking model-x, or one with all."""
    rng = random.Random(seed)
    catalogs = (history_variant("history-ax", ("model-a", SPARK)), history_catalog(),
                history_variant("history-all", EVERY_MODEL))
    return sorted(price_history(rng, 60, catalogs=catalogs)
                  + price_history(rng, 10, limit_id="codex_bengalfox", window=18_000_000, catalogs=catalogs),
                  key=order_key)


@pytest.mark.parametrize("seed", range(3), ids=[f"seed{seed}" for seed in range(3)])
async def test_reads_with_the_current_catalog_equal_the_full_history_estimate(repository, monkeypatch, seed):
    """Repeated request IDs, Spark, resets, a manual anchor, samples priced at either catalog."""
    later = history_variant("history-later", EVERY_MODEL)
    repriced = []
    rows = _history(seed)
    anchor_at = len(rows) // 2
    for index, row in enumerate(rows):
        await save(repository, row)
        if index == anchor_at:
            codex = [item for item in rows[: index + 1] if item.limit_id == "codex"]
            monkeypatch.setattr(storage, "utc_now", lambda: codex[-1].observed_at + timedelta(seconds=1))
            await repository.reset_plan_anchor(KEY, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK))
            monkeypatch.undo()
        if index % 5 == 4 or index == len(rows) - 1:
            stored = await repository.list_plan_price_snapshots(KEY)
            anchors = await repository.list_plan_anchors(KEY)
            for offset in (timedelta(seconds=1), timedelta(days=4)):
                now = row.observed_at + offset
                for price_catalog in (later, None):
                    expected = estimate_pricing_plan_capacity(stored, now=now, anchors=anchors, catalog=price_catalog)
                    actual = await AccountUsageRepository(repository._db_url).pricing_plan_estimates(
                        KEY, now=now, catalog=price_catalog)
                    assert [item.model_dump(mode="json") for item in actual] == [
                        item.model_dump(mode="json") for item in expected]
                    repriced += [item.repriced_request_count for item in actual if item.repriced_request_count]
    assert len(repriced) >= 3, repriced  # the histories do exercise repricing


# ---------------------------------------------------------------- T3: through the route, catalog by catalog


async def test_the_page_prices_what_samples_left_unpriced_at_whatever_catalog_is_current(
    repository, children, monkeypatch, tmp_path,
):
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    await gap_history(repository)
    await repository.summaries(KEY)
    before = database_state(repository)

    async def shown(price_catalog):
        use_catalog(monkeypatch, tmp_path, price_catalog)
        estimate = await page(repository)
        return (Decimal(estimate["delta_usd"]), estimate["priced_request_count"], estimate["unpriced_request_count"],
                estimate["unpriced_models"], estimate["repriced_request_count"], estimate["repriced_usd"],
                estimate["repricing_catalog_version"], estimate["repricing_catalog_sha256"])

    assert await shown(EARLIER) == (MODEL_A, 1, 2, ["model-b"], 0, "0", "earlier", catalog_digest(EARLIER))
    assert len(children) == 1
    assert await shown(CURRENT) == (MODEL_A + 2 * MODEL_B, 3, 0, [], 2, str(2 * MODEL_B), "current",
                                    catalog_digest(CURRENT))
    assert len(children) == 2
    assert (await shown(CURRENT))[4:7] == (2, str(2 * MODEL_B), "current")
    assert len(children) == 2  # the same samples, anchors and catalog: remembered
    # Repriced again at a dearer catalog; model-a's sample price stays.
    assert await shown(DEARER) == (MODEL_A + 2 * MODEL_B_DEARER, 3, 0, [], 2, str(2 * MODEL_B_DEARER),
                                   "dearer", catalog_digest(DEARER))
    assert len(children) == 3
    assert database_state(repository) == before


async def test_concurrent_readers_of_one_state_share_one_child(repository, children):
    await gap_history(repository)
    await repository.summaries(KEY)
    results = await asyncio.gather(*(AccountUsageRepository(repository._db_url).pricing_plan_estimates(
        KEY, now=NOW, catalog=CURRENT) for _ in range(16)))
    assert len(children) == 1 and all(result == results[0] for result in results)
    assert results[0][0].repriced_request_count == 2


async def test_only_the_computation_started_last_is_remembered(repository, monkeypatch):
    """Review finding: an older catalog's computation finishing last replaced the newer one's result."""
    await gap_history(repository)
    await repository.summaries(KEY)
    real, started = plan_summary_store.run_child, []
    older_inside, release = threading.Event(), threading.Event()

    def older_last(module, body, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            started.append(body["catalog"]["version"])
            if body["catalog"]["version"] == EARLIER.version:
                older_inside.set()
                assert release.wait(timeout=60)
        return real(module, body, *args, **kwargs)

    def estimates(price_catalog):
        return AccountUsageRepository(repository._db_url).pricing_plan_estimates(KEY, now=NOW, catalog=price_catalog)

    monkeypatch.setattr(plan_summary_store, "run_child", older_last)
    older = asyncio.create_task(estimates(EARLIER))
    assert await asyncio.to_thread(older_inside.wait, 60)
    assert (await estimates(CURRENT))[0].repriced_request_count == 2
    release.set()
    assert (await older)[0].repriced_request_count == 0
    assert (await estimates(CURRENT))[0].repriced_request_count == 2
    assert started == [EARLIER.version, CURRENT.version]  # the newer result is still the one remembered


# ---------------------------------------------------------------- T4: sampling knows nothing of it


async def _round(repository, identifier, seconds, entries, previous_at):
    """A capture: the candidate's prediction from the current summary, as the monitor computes it."""
    point = snap(identifier, seconds, 23, entries, previous=previous_at)
    window = (await repository.summaries(KEY)).price.windows[("codex", point.window_duration_ms)]
    prediction = await repository.preview_prediction(KEY, window, point)
    return point.model_copy(update={"prediction_activity_usd": prediction})


async def test_a_capture_after_a_repriced_read_saves_the_samples_prediction(repository):
    await gap_history(repository)
    assert (await read(repository, CURRENT)).repriced_request_count == 2
    point = await _round(repository, "s3", 30, [request("A2", 25)], BASE + timedelta(seconds=20))
    await save(repository, point)
    stored = await repository.list_plan_price_snapshots(KEY)
    assert stored[-1].snapshot_id == "s3"
    assert stored[-1].prediction_activity_usd == prediction_cycle_total(stored) == 2 * MODEL_A


@pytest.mark.parametrize("read_between", [False, True], ids=["control", "read"])
async def test_two_rounds_from_one_summary_save_as_they_did_without_repricing(repository, read_between):
    """Both rounds compute their predictions from the same summary and save in turn;
    a repriced read in between changes nothing (review finding: an aborted round)."""
    await gap_history(repository)
    first = await _round(repository, "r1", 30, [request("C1", 25, model="model-b")], BASE + timedelta(seconds=20))
    second = await _round(repository, "r2", 40, [request("C2", 35)], BASE + timedelta(seconds=30))
    await save(repository, first)
    if read_between:
        assert (await read(repository, CURRENT)).repriced_request_count == 3
    await save(repository, second)
    stored = await repository.list_plan_price_snapshots(KEY)
    assert [(item.snapshot_id, item.prediction_activity_usd) for item in stored[-2:]] == [
        ("r1", MODEL_A), ("r2", 2 * MODEL_A)]


# ---------------------------------------------------------------- T5: a new state is computed again


async def test_a_sample_that_prices_a_gap_takes_it_out_of_the_repricing(repository):
    await gap_history(repository)
    assert (await read(repository, DEARER)).delta_usd == MODEL_A + 2 * MODEL_B_DEARER
    await save(repository, snap("s3", 30, 22, [request("B1", 6, model="model-b")], price_catalog=CURRENT))
    shown = await read(repository, DEARER)
    assert (shown.delta_usd, shown.repriced_request_count, shown.repriced_usd) == (
        MODEL_A + MODEL_B + MODEL_B_DEARER, 1, MODEL_B_DEARER)
    assert (shown.priced_request_count, shown.unpriced_request_count) == (3, 0)


async def test_a_new_gap_is_counted_at_the_next_read(repository):
    await gap_history(repository)
    assert (await read(repository, CURRENT)).repriced_request_count == 2
    await save(repository, snap("s3", 30, 23, [request("B3", 25, model="model-b")]))
    shown = await read(repository, CURRENT)
    assert (shown.repriced_request_count, shown.delta_usd) == (3, MODEL_A + 3 * MODEL_B)


async def test_a_manual_anchor_reprices_only_the_gaps_after_it(repository, monkeypatch):
    await gap_history(repository)
    monkeypatch.setattr(storage, "utc_now", lambda: BASE + timedelta(seconds=21))
    await repository.reset_plan_anchor(KEY, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK))
    monkeypatch.undo()
    await save(repository, snap("s3", 30, 23, [request("B3", 25, model="model-b")]))
    shown = await read(repository, CURRENT)
    assert (shown.start_snapshot_id, shown.repriced_request_count, shown.delta_usd) == ("s2", 1, MODEL_B)


async def test_a_new_cycle_without_gaps_is_not_merged(repository):
    await gap_history(repository)
    await save(repository, snap("reset", 30, 5), snap("s3", 40, 6, [request("A3", 35)]))
    shown = await read(repository, CURRENT)
    assert (shown.start_snapshot_id, shown.delta_usd, shown.repriced_request_count) == ("reset", MODEL_A, None)


async def test_an_out_of_order_sample_is_repriced_after_the_rebuild(repository):
    await gap_history(repository)
    assert (await read(repository, CURRENT)).repriced_request_count == 2
    late = snap("late", 15, 21, [request("B0", 12, model="model-b")], previous=BASE + timedelta(seconds=10))
    await save(repository, late)
    shown = await read(repository, CURRENT)
    stored = await repository.list_plan_price_snapshots(KEY)
    assert shown == full(stored, CURRENT) and shown.repriced_request_count == 3


# ---------------------------------------------------------------- T7: failures keep the samples' prices


@pytest.mark.parametrize("boot", ["import sys; sys.exit(3)", "import time; time.sleep(60)"], ids=["crash", "hang"])
async def test_a_failed_child_leaves_the_samples_estimate_and_sampling_alone(repository, monkeypatch, caplog, boot):
    await gap_history(repository)
    await repository.summaries(KEY)  # fresh: no rebuild child is needed below
    monkeypatch.setattr(plan_summary_store, "_CHILD_BOOT", boot)
    monkeypatch.setattr(plan_repricing_store, "TIMEOUT_SECONDS", 1.0)
    with caplog.at_level(logging.WARNING, logger=plan_repricing_store.__name__):
        shown = await read(repository, CURRENT)
    assert shown == await read(repository, None)
    assert (shown.unpriced_request_count, shown.repriced_request_count) == (2, None)
    assert "Repricing unavailable" in caplog.text
    await save(repository, snap("s3", 30, 23, [request("A3", 25)]))
    assert (await repository.list_plan_price_snapshots(KEY))[-1].snapshot_id == "s3"


async def test_samples_changing_under_every_attempt_leave_the_samples_estimate(repository, monkeypatch, caplog):
    await gap_history(repository)
    path = repository._db_url.removeprefix("sqlite+aiosqlite:///")
    real, written = plan_summary_store.run_child, []

    def racing(module, request, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            # Another writer adds a sample (around the summary maintenance) before the child reads.
            point = snap(f"racer-{len(written)}", 100 + len(written), 30)
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "INSERT INTO account_plan_price_snapshots (id, account_key, observed_at, payload) "
                    "VALUES (?, ?, ?, ?)", (point.snapshot_id, KEY, point.observed_at.replace(tzinfo=None)
                                            .strftime("%Y-%m-%d %H:%M:%S.%f"), point.model_dump_json()))
            written.append(point)
        return real(module, request, *args, **kwargs)

    monkeypatch.setattr(plan_summary_store, "run_child", racing)
    monkeypatch.setattr(storage, "utc_now", lambda: NOW)  # the clock a retry judges the windows at
    with caplog.at_level(logging.WARNING, logger=storage.__name__):
        shown = await read(repository, CURRENT)
    assert len(written) == plan_repricing_store.ATTEMPTS
    assert (shown.unpriced_request_count, shown.repriced_request_count) == (2, None)
    assert "kept changing" in caplog.text


def commit_meanwhile(repository, loop, *points):
    """From the child's worker thread: another capture commits through the production path."""
    asyncio.run_coroutine_threadsafe(save(repository, *points), loop).result(timeout=60)


async def test_a_sample_committed_under_the_child_is_judged_when_the_summary_is_read_again(
    repository, monkeypatch, tmp_path,
):
    """Review finding: the retry judged a sample observed after the request began at the
    request's start, took it for one from the future, and the page lost its estimate."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    await gap_history(repository)
    await repository.summaries(KEY)
    clock = [BASE + timedelta(seconds=25)]
    monkeypatch.setattr(routes, "utc_now", lambda: clock[0])
    monkeypatch.setattr(storage, "utc_now", lambda: clock[0])
    loop, real, asked = asyncio.get_running_loop(), plan_summary_store.run_child, []

    def racing(module, body, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            asked.append(module)
            if len(asked) == 1:  # a capture observed at 30 s commits before the child reads; time moves on
                commit_meanwhile(repository, loop, snap("s3", 30, 23, [request("B3", 25, model="model-b")]))
                clock[0] = BASE + timedelta(seconds=31)
        return real(module, body, *args, **kwargs)

    monkeypatch.setattr(plan_summary_store, "run_child", racing)
    estimate = await page(repository)
    assert len(asked) == 2
    assert (estimate["status"], estimate["end_snapshot_id"], Decimal(estimate["delta_usd"]),
            estimate["repriced_request_count"], estimate["unpriced_request_count"]) == (
        "estimated", "s3", MODEL_A + 3 * MODEL_B, 3, 0)


async def test_a_summary_that_cannot_be_read_again_leaves_the_estimate_already_read(
    repository, monkeypatch, tmp_path, caplog,
):
    """Review finding: a late sample made the retry rebuild the summary, the rebuild
    failed and the page answered 503."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    await gap_history(repository)
    await repository.summaries(KEY)
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    monkeypatch.setattr(storage, "utc_now", lambda: NOW)
    loop, real, raced = asyncio.get_running_loop(), plan_summary_store.run_child, []

    def racing(module, body, *args, **kwargs):
        if module == plan_summary_store.__name__:
            raise plan_summary_store.OneShotChildError("summary rebuild could not start")
        if not raced:  # a late sample (observed before the latest) commits: the summary must be rebuilt
            raced.append(module)
            commit_meanwhile(repository, loop, snap("late", 15, 21, [request("B0", 12, model="model-b")],
                                                    previous=BASE + timedelta(seconds=10)))
        return real(module, body, *args, **kwargs)

    monkeypatch.setattr(plan_summary_store, "run_child", racing)
    with caplog.at_level(logging.WARNING, logger=storage.__name__):
        estimate = await page(repository)
    assert (estimate["status"], estimate["end_snapshot_id"], Decimal(estimate["delta_usd"]),
            estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (
        "estimated", "s2", MODEL_A, 2, None)
    assert "could not be read again" in caplog.text


async def test_a_database_error_reading_the_summary_again_leaves_the_estimate_already_read(
    repository, monkeypatch, tmp_path, caplog,
):
    """Review finding: the retry's summary read failing in SQLite (database is locked) answered 500."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    await gap_history(repository)
    await repository.summaries(KEY)
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    monkeypatch.setattr(storage, "utc_now", lambda: NOW)
    loop, real, real_read, raced = asyncio.get_running_loop(), plan_summary_store.run_child, \
        plan_summary_store.read_fresh, []

    def racing(module, body, *args, **kwargs):
        if module == plan_repricing_store.__name__ and not raced:  # a capture commits: the child reads it
            raced.append(module)
            commit_meanwhile(repository, loop, snap("s3", 30, 23, [request("A3", 25)]))
        return real(module, body, *args, **kwargs)

    async def locked(db_url, account_key):
        if raced:
            raise OperationalError("SELECT payload FROM account_plan_summaries", {},
                                   sqlite3.OperationalError("database is locked"))
        return await real_read(db_url, account_key)

    monkeypatch.setattr(plan_summary_store, "run_child", racing)
    monkeypatch.setattr(plan_summary_store, "read_fresh", locked)
    with caplog.at_level(logging.WARNING, logger=storage.__name__):
        estimate = await page(repository)
    assert (estimate["status"], estimate["end_snapshot_id"], Decimal(estimate["delta_usd"]),
            estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (
        "estimated", "s2", MODEL_A, 2, None)
    assert "could not be read again" in caplog.text


async def test_a_retry_judges_the_windows_after_reading_them_and_never_earlier_than_before(
    repository, monkeypatch, tmp_path,
):
    """Review finding: the retry took the time before reading the summary, so a sample read
    with it looked like one from the future; and a clock stepping back did the same to a
    sample this request had already judged."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    await gap_history(repository)
    await repository.summaries(KEY)
    clock = [BASE + timedelta(seconds=25)]
    monkeypatch.setattr(routes, "utc_now", lambda: clock[0])
    monkeypatch.setattr(storage, "utc_now", lambda: clock[0])
    loop, real, real_read, asked, later = asyncio.get_running_loop(), plan_summary_store.run_child, \
        plan_summary_store.read_fresh, [], []

    def racing(module, body, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            asked.append(module)
            if len(asked) == 1:  # a capture observed at 30 s commits; the clock passes it while the summary is read
                commit_meanwhile(repository, loop, snap("s3", 30, 23, [request("A3", 26)]))
                later.append(BASE + timedelta(seconds=33))
            elif len(asked) == 2:  # one observed at 32 s commits, then the clock steps back to 29 s
                commit_meanwhile(repository, loop, snap("s4", 32, 24, [request("A4", 31)],
                                                        previous=BASE + timedelta(seconds=30)))
                clock[0] = BASE + timedelta(seconds=29)
        return real(module, body, *args, **kwargs)

    async def reading(db_url, account_key):
        result = await real_read(db_url, account_key)
        if later:
            clock[0] = later.pop()
        return result

    monkeypatch.setattr(plan_summary_store, "run_child", racing)
    monkeypatch.setattr(plan_summary_store, "read_fresh", reading)
    estimate = await page(repository)
    assert len(asked) == 3
    assert (estimate["status"], estimate["end_snapshot_id"], Decimal(estimate["delta_usd"]),
            estimate["repriced_request_count"], estimate["unpriced_request_count"]) == (
        "estimated", "s4", 3 * MODEL_A + 2 * MODEL_B, 2, 0)


async def test_the_repricing_gives_up_at_the_reads_deadline_and_keeps_the_samples_estimate(
    repository, monkeypatch, tmp_path, caplog,
):
    """Review finding: retries and summary re-reads shared no deadline (minutes in the worst case)."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    await gap_history(repository)
    await repository.summaries(KEY)
    real, release = plan_summary_store.run_child, threading.Event()

    def held(module, body, *args, **kwargs):
        if module == plan_repricing_store.__name__:
            assert release.wait(timeout=10)
        return real(module, body, *args, **kwargs)

    monkeypatch.setattr(plan_summary_store, "run_child", held)
    monkeypatch.setattr(plan_repricing_store, "DEADLINE_SECONDS", 0.0, raising=False)
    try:
        with caplog.at_level(logging.WARNING, logger=storage.__name__):
            estimate = await page(repository)
    finally:
        release.set()
    assert (Decimal(estimate["delta_usd"]), estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (
        MODEL_A, 2, None)
    assert "deadline" in caplog.text
    monkeypatch.setattr(plan_repricing_store, "DEADLINE_SECONDS", 30.0, raising=False)
    assert (await page(repository))["repriced_request_count"] == 2  # the child ran on; the next read has it


async def test_a_capture_answers_with_the_samples_estimate_and_never_waits_for_repricing(
    repository, children, monkeypatch, tmp_path,
):
    """Review finding: POST /capture waited for the repricing child; sampling never triggers or waits for it."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    await MonitorRepository(repository._db_url).init_db()
    await gap_history(repository)
    point = snap("s3", 30, 23, [request("B3", 25, model="model-b")])

    async def capture(*, repository=None):
        return account(), [quota(point)], [], [point]

    at = BASE + timedelta(seconds=31)
    monkeypatch.setattr(routes, "capture_account", capture)
    monkeypatch.setattr(routes, "utc_now", lambda: at)
    monkeypatch.setattr(monitor_storage, "utc_now", lambda: at)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_account_repository] = lambda: AccountUsageRepository(repository._db_url)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.post("/api/account-usage/capture", json={})
    assert reply.status_code == 200, reply.text[:300]
    (estimate,) = reply.json()["data"]["pricing_plan_estimates"]
    assert (estimate["end_snapshot_id"], estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (
        "s3", 3, None)
    assert children == []
    assert (await page(repository))["repriced_request_count"] == 3  # the account page reprices


def in_process(body):
    """What the repricing child replies to ``body``, computed here and returned as the runner does (JSON)."""
    connection = plan_summary_store.open_read_only(body["db_path"])
    try:
        return json.loads(json.dumps(plan_repricing_store.compute_repricing(connection, body)))
    finally:
        connection.close()


def _each_cycle(**changes):
    return lambda reply: {**reply, "cycles": [[*cycle[:-1], {**cycle[-1], **changes}] for cycle in reply["cycles"]]}


MALFORMED = {
    "fingerprint-null": lambda reply: {**reply, "fingerprint": None},
    "cycles-empty": lambda reply: {**reply, "cycles": []},
    "cycle-other-catalog": _each_cycle(catalog_sha256="0" * 64),
    "priced-beyond-the-cycle": _each_cycle(priced=3),
    "total-a-float": _each_cycle(total=0.0234),
    "total-out-of-range": _each_cycle(total="1e1000000"),
}


@pytest.mark.parametrize("doctor", list(MALFORMED.values()), ids=list(MALFORMED))
async def test_a_malformed_reply_keeps_the_samples_estimate_and_is_not_remembered(
    repository, monkeypatch, tmp_path, caplog, doctor,
):
    """Review finding: ``fingerprint: null`` answered 500 and ``cycles: []`` was remembered as a result."""
    use_catalog(monkeypatch, tmp_path, CURRENT)
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    await gap_history(repository)
    await repository.summaries(KEY)
    real = plan_summary_store.run_child

    def doctored(module, body, *args, **kwargs):
        if module != plan_repricing_store.__name__:
            return real(module, body, *args, **kwargs)
        return doctor(in_process(body))

    monkeypatch.setattr(plan_summary_store, "run_child", doctored)
    with caplog.at_level(logging.WARNING, logger=plan_repricing_store.__name__):
        estimate = await page(repository)
    assert (Decimal(estimate["delta_usd"]), estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (
        MODEL_A, 2, None)
    assert "malformed" in caplog.text
    monkeypatch.setattr(plan_summary_store, "run_child", real)
    assert (await page(repository))["repriced_request_count"] == 2  # not remembered: the next read asks again


ELSEWHERE = {
    "other-samples": lambda reply: {**reply, "fingerprint": [reply["fingerprint"][0] + 1, "elsewhere"]},
    "other-catalog": lambda reply: {**_each_cycle(catalog_sha256="f" * 64)(reply), "catalog_sha256": "f" * 64},
}


@pytest.mark.parametrize("elsewhere", list(ELSEWHERE.values()), ids=list(ELSEWHERE))
async def test_a_well_formed_reply_about_another_state_is_asked_again(repository, monkeypatch, elsewhere):
    await gap_history(repository)
    await repository.summaries(KEY)
    replies = []

    def elsewhere_first(module, body, *args, **kwargs):
        replies.append(in_process(body))
        return elsewhere(replies[-1]) if len(replies) == 1 else replies[-1]

    monkeypatch.setattr(plan_summary_store, "run_child", elsewhere_first)
    monkeypatch.setattr(storage, "utc_now", lambda: NOW)  # the clock a retry judges the windows at
    assert (await read(repository, CURRENT)).repriced_request_count == 2
    assert len(replies) == 2


async def test_an_unreadable_catalog_keeps_the_samples_estimate_and_the_page(repository, monkeypatch, tmp_path):
    await gap_history(repository)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(broken))
    monkeypatch.setattr(routes, "utc_now", lambda: NOW)
    estimate = await page(repository)
    assert (estimate["unpriced_request_count"], estimate["repriced_request_count"]) == (2, None)


async def test_an_in_memory_database_is_not_repriced_on_the_loop(caplog):
    auto, _ = fold_window([snap("baseline", 0, 20), snap("s1", 10, 21, [request("B", 5, model="model-b")])])
    cycles = {("codex", WEEK, "auto"): auto}
    with caplog.at_level(logging.WARNING, logger=plan_repricing_store.__name__):
        assert await plan_repricing_store.reprice_shown_cycles(
            "sqlite+aiosqlite:///:memory:", KEY, (2, "s1"), cycles, CURRENT) == {}
    assert "in-memory" in caplog.text
