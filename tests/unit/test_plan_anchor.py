"""A chosen counting start is a saved observation, kept without touching any evidence.

What an estimate makes of it is covered in ``services/test_plan_window_estimates``.
"""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from aiteam.api.routes import account_usage as routes
from aiteam.clock import utc_now
from aiteam.storage import account_usage as storage
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.types import PlanUsageSnapshot, PricingAccount, PricingPlanAnchorReset, PricingQuotaSnapshot

from ._codex_plan import WEEK_MS, account_key, observe

KEY, OTHER = account_key("first"), account_key("second")
FIVE_HOURS_MS = 18_000_000
REQUEST = PricingPlanAnchorReset(limit_id="codex", window_duration_ms=WEEK_MS)
RESET_URL = f"/api/account-usage/{KEY}/plan-anchor/reset"


def raw_evidence(location):
    with sqlite3.connect(location) as database:
        tables = [row[0] for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name <> 'account_plan_price_anchors'")]
        return {table: database.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in tables}


@pytest.fixture
def client(tmp_path, monkeypatch):
    location = tmp_path / "anchors.sqlite"
    repository = AccountUsageRepository(f"sqlite+aiosqlite:///{location}")
    began = utc_now().replace(microsecond=0) - timedelta(hours=1)
    state = SimpleNamespace(now=began + timedelta(hours=1), began=began, resets_at=began + timedelta(days=4))
    monkeypatch.setattr(storage, "utc_now", lambda: state.now)
    monkeypatch.setattr(routes, "utc_now", lambda: state.now)

    async def forbidden_capture():
        raise AssertionError("reset and GET must not capture native usage")

    monkeypatch.setattr(routes, "capture_local_plan", forbidden_capture)

    @asynccontextmanager
    async def lifespan(app):
        await repository.init_db()
        await MonitorRepository(repository.db_url).init_db()
        yield
        await engine_pool.get_engine(repository.db_url).dispose()

    app = FastAPI(lifespan=lifespan)
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_account_repository] = lambda: repository
    with TestClient(app) as connected:
        def saved(percent, minutes, *, key=KEY, **fields):
            async def save():
                return await observe(repository.db_url, key, percent, fields.pop("resets_at", state.resets_at),
                                     at=state.began + timedelta(minutes=minutes), **fields)
            return connected.portal.call(save)

        yield connected, repository, state, saved


def get_estimates(connected, key=KEY):
    result = connected.get(f"/api/account-usage/{key}", params={"include_pricing": "false"})
    assert result.status_code == 200, result.text
    return result.json()["data"]["pricing_plan_estimates"]


def reset(connected, **changes):
    return connected.post(RESET_URL, json={"limit_id": "codex", "window_duration_ms": WEEK_MS, **changes})


def test_a_reset_is_kept_across_a_restart_and_changes_no_evidence(client, tmp_path):
    connected, repository, state, saved = client
    saved(20, 0)
    latest = saved(25, 10)
    before = raw_evidence(tmp_path / "anchors.sqlite")
    response = reset(connected)
    assert response.status_code == 200, response.text
    anchor = response.json()["data"]
    assert (anchor["snapshot_id"], anchor["used_percent"], anchor["revision"]) == (latest.snapshot_id, 25, 1)
    assert anchor["observed_at"] == latest.observed_at.isoformat().replace("+00:00", "Z")
    state.now += timedelta(seconds=1)
    assert reset(connected).json()["data"] == anchor  # the same sample again: nothing changes
    connected.portal.call(engine_pool.get_engine(repository.db_url).dispose)
    reopened = AccountUsageRepository(repository.db_url)
    connected.app.dependency_overrides[routes.get_account_repository] = lambda: reopened
    (result,) = get_estimates(connected)
    assert (result["status"], result["start_snapshot_id"], result["delta_used_percent"]) == (
        "collecting", latest.snapshot_id, 0)
    assert result["estimated_total_usd"] is None and result["delta_usd"] is None
    assert raw_evidence(tmp_path / "anchors.sqlite") == before
    following = saved(26, 20)
    second = reset(connected).json()["data"]
    assert (second["revision"], second["snapshot_id"]) == (2, following.snapshot_id)


def test_a_reset_takes_the_accounts_own_main_window_of_the_asked_length(client):
    connected, repository, state, saved = client
    saved(20, 0)
    main = saved(21, 10)
    saved(9, 10, duration_ms=FIVE_HOURS_MS, resets_at=state.began + timedelta(hours=4))
    saved(50, 10, limit_id="codex_bengalfox")
    saved(60, 15, key=OTHER)
    other = get_estimates(connected, OTHER)
    response = reset(connected)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["snapshot_id"] == main.snapshot_id
    assert get_estimates(connected, OTHER) == other
    assert connected.portal.call(repository.list_plan_anchors, OTHER) == []
    assert [(item["limit_id"], item["window_duration_ms"], item["start_snapshot_id"])
            for item in get_estimates(connected) if item["start_snapshot_id"]] == [
        ("codex", WEEK_MS, main.snapshot_id)]


@pytest.mark.parametrize("body", [
    {"limit_id": "spark", "window_duration_ms": WEEK_MS},
    {"limit_id": "codex", "window_duration_ms": str(WEEK_MS)},
    {"limit_id": "codex", "window_duration_ms": True},
    {"limit_id": "codex", "window_duration_ms": 0},
    {"limit_id": "codex", "window_duration_ms": WEEK_MS, "snapshot_id": "chosen"},
    {"limit_id": "codex"},
])
def test_reset_body_is_strict_and_never_accepts_a_client_chosen_snapshot(client, body):
    assert client[0].post(RESET_URL, json=body).status_code == 422


def test_reset_missing_account_missing_observation_and_expired_window(client):
    connected, repository, state, saved = client
    assert reset(connected).status_code == 404
    account = PricingAccount(account_key=KEY, label="Local fixture", created_at=state.began)
    connected.portal.call(repository.upsert_account, account)
    assert reset(connected).status_code == 409
    connected.portal.call(repository.add_snapshot, PricingQuotaSnapshot(
        snapshot_id="quota-only", account_key=KEY, limit_id="codex", window_duration_ms=WEEK_MS, used_percent=5,
        resets_at=state.resets_at, observed_at=state.began, source="codex_app_server"))
    assert reset(connected).status_code == 409
    saved(20, 10)
    assert reset(connected, window_duration_ms=FIVE_HOURS_MS).status_code == 409
    state.now = state.resets_at
    assert reset(connected).status_code == 409
    assert connected.portal.call(repository.list_plan_anchors, KEY) == []


async def test_reset_waits_for_the_sampling_transaction_then_chooses_its_latest_point(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'concurrent.sqlite'}"
    first, second = AccountUsageRepository(url), AccountUsageRepository(url)
    await first.init_db()
    resets_at = utc_now() + timedelta(days=3)
    baseline = await observe(url, KEY, 20, resets_at)
    latest = PlanUsageSnapshot.model_validate({
        **baseline.model_dump(mode="python"), "snapshot_id": "committing", "observed_at": utc_now()})
    reset_started = asyncio.Event()

    async def reset_after_start():
        reset_started.set()
        return await second.reset_plan_anchor(KEY, REQUEST)

    try:
        async with first._write_session() as session:
            await first._add_snapshot(session, PricingQuotaSnapshot(
                **{name: getattr(latest, name) for name in (
                    "snapshot_id", "account_key", "limit_id", "window_duration_ms", "resets_at", "observed_at",
                    "used_percent")}, source="codex_app_server"))
            await first._add_plan_snapshot(session, latest)
            pending = asyncio.create_task(reset_after_start())
            await reset_started.wait()
            await asyncio.sleep(0.03)
            assert not pending.done()
        anchor = await pending
        assert anchor.snapshot_id == latest.snapshot_id
        repeated = await asyncio.gather(
            first.reset_plan_anchor(KEY, REQUEST), second.reset_plan_anchor(KEY, REQUEST),
        )
        assert repeated == [anchor, anchor]
        assert (await second.list_plan_anchors(KEY)) == [anchor]
    finally:
        await engine_pool.get_engine(url).dispose()


async def test_old_database_without_anchor_table_is_read_compatible(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'legacy.sqlite'}"
    repository = AccountUsageRepository(url)
    await repository.init_db()
    await observe(url, KEY, 20, utc_now() + timedelta(days=3))
    try:
        async with engine_pool.get_engine(url).begin() as connection:
            await connection.execute(text("DROP TABLE account_plan_price_anchors"))
        assert await repository.list_plan_anchors(KEY) == []
        async with engine_pool.get_engine(url).connect() as connection:
            assert await connection.scalar(text(
                "SELECT count(*) FROM sqlite_master WHERE name='account_plan_price_anchors'",
            )) == 0
    finally:
        await engine_pool.get_engine(url).dispose()


def test_an_anchor_chosen_elsewhere_is_stored_only_at_its_own_sample(client, tmp_path):
    """``PUT .../plan-anchor``: the center stores the anchor an edge chose. The sample must
    be there with the same values; the revision is counted where it is stored."""
    connected, repository, _, saved = client
    first = saved(20, 0)
    proposed = connected.portal.call(repository.propose_plan_anchor, KEY, REQUEST)
    with sqlite3.connect(tmp_path / "anchors.sqlite") as database:  # proposing stores nothing
        assert database.execute("SELECT count(*) FROM account_plan_price_anchors").fetchone() == (0,)
    url = f"/api/account-usage/{KEY}/plan-anchor"
    body = proposed.model_dump(mode="json")
    assert connected.put(url, json={**body, "snapshot_id": "not-here"}).status_code == 409
    assert connected.put(url, json={**body, "used_percent": body["used_percent"] + 1}).status_code == 409
    assert connected.put(f"/api/account-usage/{'f' * 64}/plan-anchor", json=body).status_code == 400
    stored = connected.put(url, json={**body, "revision": 7})
    assert stored.status_code == 200, stored.text
    assert stored.json()["data"]["revision"] == 1 and stored.json()["data"]["snapshot_id"] == first.snapshot_id
    assert connected.put(url, json=body).json()["data"] == stored.json()["data"]  # the same sample: unchanged
    (result,) = get_estimates(connected)
    assert result["start_snapshot_id"] == first.snapshot_id and result["status"] == "collecting"
