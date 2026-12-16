"""Account usage round trips use only an isolated SQLite database and fake capture."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiteam.api.routes import account_usage as routes
from aiteam.clock import utc_now
from aiteam.services.codex_account_capture import CodexAccountCaptureError
from aiteam.storage import account_monitor
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import PricingAccount, PricingQuotaSnapshot

KEY = "a" * 64
OTHER = "b" * 64


def snapshot(identifier, percent, hour, key=KEY, **updates):
    values = dict(
        snapshot_id=identifier, account_key=key, limit_id="codex",
        used_percent=Decimal(percent), window_duration_ms=604800000,
        resets_at=datetime(2026, 9, 19, 8, tzinfo=UTC),
        observed_at=datetime(2026, 9, 14, hour, tzinfo=UTC), source="codex_app_server",
    )
    values.update(updates)
    return PricingQuotaSnapshot(**values)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
    repository = AccountUsageRepository(f"sqlite+aiosqlite:///{tmp_path / 'accounts.sqlite'}")

    @asynccontextmanager
    async def lifespan(app):
        await repository.init_db()
        await MonitorRepository(repository._db_url).init_db()
        for key in (KEY, OTHER):
            account = PricingAccount(
                account_key=key, label="测试账号" if key == KEY else "另一账号",
                created_at=datetime(2026, 9, 14, 5, tzinfo=UTC),
            )
            await repository.save_capture(account, [snapshot(f"{key}-first", "12", 5, key)])
        await repository.add_snapshot(snapshot("start", "12", 5))
        await repository.add_snapshot(snapshot("end", "16", 6))
        yield
        await close_db()

    app = FastAPI(lifespan=lifespan)
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_account_repository] = lambda: repository
    with TestClient(app) as connected:
        yield connected


def test_accounts_and_native_snapshots_remain_separate(client):
    accounts = client.get("/api/account-usage").json()["data"]["accounts"]
    assert {a["account_key"] for a in accounts} == {KEY, OTHER}
    data = client.get(f"/api/account-usage/{KEY}").json()["data"]
    # The detail is a summary: latest capture plus a count; history is paged.
    assert "snapshots" not in data
    assert data["snapshot_count"] == 3
    assert [s["snapshot_id"] for s in data["latest_snapshots"]] == ["end"]
    assert set(data) == {
        "account", "snapshot_count", "latest_snapshots", "price_catalog", "pricing_plan_estimates"}
    assert "email" not in str(data)
    page = client.get(f"/api/account-usage/{KEY}/snapshots", params={"limit": 2}).json()["data"]
    assert [s["snapshot_id"] for s in page["items"]] == ["end", "start"]
    assert page["total"] == 3 and page["next_cursor"]
    rest = client.get(
        f"/api/account-usage/{KEY}/snapshots", params={"limit": 2, "before": page["next_cursor"]},
    ).json()["data"]
    assert [s["snapshot_id"] for s in rest["items"]] == [f"{KEY}-first"]
    assert rest["next_cursor"] is None
    assert all(s["account_key"] == KEY for s in page["items"] + rest["items"])
    bad = client.get(f"/api/account-usage/{KEY}/snapshots", params={"before": "garbage"})
    assert bad.status_code == 422


def test_an_unreadable_catalog_leaves_the_rest_of_the_detail_as_it_is(client, monkeypatch, tmp_path):
    whole = client.get(f"/api/account-usage/{KEY}").json()["data"]
    assert whole["price_catalog"] is not None
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(tmp_path / "removed-catalog.json"))
    response = client.get(f"/api/account-usage/{KEY}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == whole | {"price_catalog": None}


def test_batches_an_earlier_version_imported_stay_stored_and_out_of_the_answer(client, tmp_path):
    """Importing them is gone; what was imported cannot be rebuilt, so the rows outlive the feature."""
    path = tmp_path / "accounts.sqlite"
    asyncio.run(StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db())
    before = client.get(f"/api/account-usage/{KEY}").json()
    payload = {"batch_id": "batch-one", "account_key": KEY, "start_snapshot_id": "start", "end_snapshot_id": "end"}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO account_usage_batches (batch_id, account_key, created_at, payload) VALUES (?, ?, ?, ?)",
                   ("batch-one", KEY, "2026-09-14 06:00:00.000000", json.dumps(payload)))
        db.execute("INSERT INTO account_usage_request_dedupe (account_key, request_id, batch_id) VALUES (?, ?, ?)",
                   (KEY, "response-one", "batch-one"))

    def stored():
        with closing(sqlite3.connect(path)) as db:
            return [db.execute(f"SELECT * FROM {table}").fetchall()
                    for table in ("account_usage_batches", "account_usage_request_dedupe")]

    imported = stored()
    assert [len(rows) for rows in imported] == [1, 1]
    asyncio.run(StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db())  # the upgraded service starts
    assert client.get(f"/api/account-usage/{KEY}").json() == before
    # What a page loaded before the upgrade still asks for.
    assert client.get(f"/api/account-usage/{KEY}", params={"include_pricing": "false"}).json() == before
    assert client.post(f"/api/account-usage/{KEY}/batches", json={}).status_code == 404
    assert stored() == imported


def test_capture_is_explicit_and_preserves_alias(client, monkeypatch):
    account = PricingAccount(
        account_key=KEY, label="Codex 自动标签", created_at=datetime(2026, 9, 14, 7, tzinfo=UTC),
    )
    called = []

    async def fake_capture():
        called.append(True)
        return account, [snapshot("native-new", "17", 7)], []

    monkeypatch.setattr(routes, "capture_local_plan", fake_capture)
    assert client.patch(f"/api/account-usage/{KEY}/label", json={"label": "我的主账号"}).status_code == 200
    client.get(f"/api/account-usage/{KEY}")
    assert called == []
    response = client.post("/api/account-usage/capture", json={})
    assert response.status_code == 200, response.text
    assert called == [True]
    assert response.json()["data"]["account"]["label"] == "我的主账号"
    data = client.get(f"/api/account-usage/{KEY}").json()["data"]
    assert any(s["snapshot_id"] == "native-new" for s in data["latest_snapshots"])


def test_capture_failure_is_not_successful_zero_and_does_not_write(client, monkeypatch):
    async def failed_capture():
        raise CodexAccountCaptureError("原生账号采样不可用")

    monkeypatch.setattr(routes, "capture_local_plan", failed_capture)
    before = client.get(f"/api/account-usage/{KEY}").json()
    response = client.post("/api/account-usage/capture", json={})
    assert response.status_code == 503
    assert response.json()["detail"] == "原生账号采样不可用"
    assert client.get(f"/api/account-usage/{KEY}").json() == before


def test_a_capture_that_outlives_its_claim_saves_nothing(client, monkeypatch):
    """By then another capture may hold the source, and this one's reading may be of an earlier login."""
    unseen = "d" * 64

    async def slow_capture():
        monkeypatch.setattr(account_monitor, "utc_now", lambda: utc_now() + timedelta(seconds=61))
        return (PricingAccount(account_key=unseen, label="未见过", created_at=utc_now()),
                [snapshot("too-late", "17", 7, unseen)], [])

    monkeypatch.setattr(routes, "capture_local_plan", slow_capture)
    response = client.post("/api/account-usage/capture", json={})
    assert (response.status_code, response.json()["detail"]) == (409, "采样占用已过期，旧结果未保存；请重新采样")
    assert client.get(f"/api/account-usage/{unseen}").status_code == 404


def test_missing_account_and_blank_alias_fail_without_creating_accounts(client):
    assert client.get(f"/api/account-usage/{'c' * 64}").status_code == 404
    assert client.get("/api/account-usage/not-a-key").status_code == 422
    assert client.patch(f"/api/account-usage/{KEY}/label", json={"label": "  "}).status_code == 422
