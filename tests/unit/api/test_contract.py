"""The interface contract, checked in one place (docs/shared-local-service-design.md 4.6, 4.8).

A client declares the contract it speaks (``X-AITeam-Contract``) and may name the lowest
service generation it works with (``X-AITeam-Contract-Needs``, default its own). The
service refuses a declared client outside its window with 426 and a line naming the
installation to update, before the request queues for a database slot; it serves a
request that declares nothing. Health and shutdown answer every generation. Every
request's declaration is counted in the request ledger, by caller bucket.

The app here is the real one (create_app): the middleware in its place in the stack,
the real health route, the real ledger type with a recording bus.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

import aiteam
from aiteam.api import contract
from aiteam.api.contract import CONTRACT_WINDOW, CONTROL_PLANE_PATHS, ContractMiddleware, refusal
from aiteam.api.request_ledger import CONTRACTS, RequestLedger
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER, CONTRACT_NEEDS_HEADER
from aiteam.types import ContractMismatch, ContractMismatchReason, ContractWindow, HealthAnswer

WINDOW = ContractWindow(current=3, oldest_client=2)


class _Bus:
    def __init__(self):
        self.rollups: list[dict] = []

    async def emit(self, event_type, source, data):
        self.rollups.append(data)


@pytest.mark.parametrize(("declared", "needs", "reason"), [
    (None, None, None),  # a release before the contract, a browser, a script
    ("2", None, None),
    ("3", None, None),
    (" 3 ", None, None),
    ("4", "3", None),  # a newer client that says it works with this service
    ("1", None, ContractMismatchReason.CLIENT_TOO_OLD),
    ("0", "1", ContractMismatchReason.CLIENT_TOO_OLD),
    ("4", None, ContractMismatchReason.SERVICE_TOO_OLD),  # needs its own generation by default
    ("3", "4", ContractMismatchReason.SERVICE_TOO_OLD),
    (None, "4", ContractMismatchReason.SERVICE_TOO_OLD),
    ("two", None, ContractMismatchReason.UNREADABLE),
    ("3", "", ContractMismatchReason.UNREADABLE),
    ("-1", None, ContractMismatchReason.UNREADABLE),
    ("３", None, ContractMismatchReason.UNREADABLE),  # a full-width digit is not a generation
    ("1" * 10, None, ContractMismatchReason.UNREADABLE),
], ids=lambda value: repr(value))
def test_refusal_decides_by_the_window(declared, needs, reason):
    refused = refusal(declared, needs, WINDOW)
    assert (refused and refused.reason) == reason
    if refused is not None:
        assert refused.update == ("service" if reason is ContractMismatchReason.SERVICE_TOO_OLD else "client")
        assert refused.contract == WINDOW and refused.service_version == aiteam.__version__
        assert aiteam.__version__ in refused.detail and "没有改动" in refused.detail


def test_the_window_is_this_code_s_contract_and_serves_releases_before_it():
    """Design 4.6: the check began at generation 2 serving 1. Generation 3 removed
    GET /api/wake/actionable (task 9120da71); its last users fail open, so 1 is still served.
    Generation 4 removed POST /api/account-usage/{account_key}/batches and the detail's
    ``include_pricing`` (task 5d463ec0): no hook, MCP tool or command used either, and a
    page opened before the upgrade is answered as before.
    Generation 5 adds the usage transfer routes and longer origin filters (task 5d463ec0).
    Generation 6 adds per-harness catalog fields to the pricing usage series (task 2aac4977).
    Generation 7 adds Claude pricing status and retires the dashboard-only PUT (task ccd2c9ec), and
    removes GET /api/usage/scopes, /unattributed and /probe with the attribution page they served
    (task 1d3a5591): no hook, MCP tool or command ever used them, so 1 is still served.
    Generation 8 adds the reads the Dashboard pages are built on, such as GET /api/meetings and
    /api/projects/briefs (task 9ff715f0); no answer an older client reads changed.
    Generation 9 adds GET /api/overview, which the side rail on every page reads (task 9ff715f0)."""
    assert CONTRACT_WINDOW == ContractWindow(current=API_CONTRACT, oldest_client=1)
    assert API_CONTRACT == 9


def test_the_pages_need_a_generation_this_service_speaks():
    """The Dashboard asks for a restart while the service is older than its pages need."""
    health = (Path(__file__).parents[3] / "dashboard/src/api/health.ts").read_text(encoding="utf-8")
    needed = int(re.search(r"^const PAGES_NEED_CONTRACT = (\d+);$", health, re.MULTILINE)[1])
    assert needed <= API_CONTRACT


@pytest.mark.parametrize(("previous", "current"), [
    (4, 5),
    (5, 6),
    (6, 7),
    (7, API_CONTRACT),
], ids=["usage-transfer", "per-harness-catalogs", "claude-prices-and-provider-filter", "dashboard-page-reads"])
def test_clients_can_explicitly_read_the_previous_contract(previous, current):
    old_service = ContractWindow(current=previous, oldest_client=1)
    new_service = ContractWindow(current=current, oldest_client=1)
    assert refusal(str(previous), None, new_service) is None
    rejected = refusal(str(current), None, old_service)
    assert rejected is not None and rejected.reason == ContractMismatchReason.SERVICE_TOO_OLD
    assert rejected.update == "service" and rejected.contract == old_service
    assert refusal(str(current), str(previous), old_service) is None


# ---------------------------------------------------------------- in the app


@pytest.fixture()
def served(monkeypatch, tmp_path):
    """The real app on an empty data directory, its contract middleware counting into a
    ledger of its own; yields (client, ledger, bus). The lifespan does not run: the
    middleware answers before anything needs the database."""
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    bus = _Bus()
    ledger = RequestLedger(bus)
    monkeypatch.setattr(contract, "request_ledger", ledger)  # the stack is built on the first request
    from aiteam.api.app import create_app

    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)
    client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1")
    yield client, ledger, bus
    asyncio.run(client.aclose())


def _get(client, path, headers=None):
    return asyncio.run(client.get(path, headers=headers or {}))


def _counted(ledger: RequestLedger, bus: _Bus) -> dict[str, int]:
    asyncio.run(ledger.flush_all())
    totals: dict[str, int] = {}
    for rollup in bus.rollups:
        for name, value in rollup.get(CONTRACTS, {}).items():
            totals[name] = totals.get(name, 0) + value
    return totals


@pytest.mark.parametrize("headers", [
    {CONTRACT_HEADER: "0"},
    {CONTRACT_HEADER: str(API_CONTRACT), CONTRACT_NEEDS_HEADER: str(API_CONTRACT + 1)},
    {CONTRACT_HEADER: "not a number"},
], ids=["client-too-old", "service-too-old", "unreadable"])
def test_a_client_outside_the_window_gets_426_with_the_line_to_show(served, headers):
    client, _, _ = served
    response = _get(client, "/api/tasks/some-task", headers)
    assert response.status_code == 426
    body = ContractMismatch.model_validate(response.json())  # the shared type, as a client parses it
    assert body.error == "contract_mismatch"
    assert body.contract == CONTRACT_WINDOW and body.service_version == aiteam.__version__
    assert body.declared == headers[CONTRACT_HEADER] and body.needs == headers.get(CONTRACT_NEEDS_HEADER)
    assert body.detail.endswith("本机服务没有改动，其他会话照常使用。")


def test_the_refusal_comes_before_the_database_queue(served, monkeypatch):
    """A refused request never asks the throttle (and never waits behind a busy database)."""
    from aiteam.api.middleware import SQLiteConcurrencyMiddleware

    asked = []
    real = SQLiteConcurrencyMiddleware.dispatch

    async def dispatch(self, request, call_next):
        asked.append(request.url.path)
        return await real(self, request, call_next)

    monkeypatch.setattr(SQLiteConcurrencyMiddleware, "dispatch", dispatch)
    client, _, _ = served
    assert _get(client, "/api/tasks/some-task", {CONTRACT_HEADER: "0"}).status_code == 426
    assert asked == []


async def _echo(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


@pytest.mark.parametrize("path", sorted(CONTROL_PLANE_PATHS))
def test_health_and_shutdown_answer_every_generation(path):
    """Where a client reads the window, and what an explicit restart sends, are never
    refused (the real shutdown ends the process, so the route behind is a stand-in)."""
    bus = _Bus()
    ledger = RequestLedger(bus)
    transport = httpx.ASGITransport(app=ContractMiddleware(_echo, ledger))

    async def ask():
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.post(path, headers={CONTRACT_HEADER: "0"})

    assert asyncio.run(ask()).status_code == 200
    assert _counted(ledger, bus) == {"0|hook-or-mcp": 1}


def test_health_declares_the_window(served):
    client, _, _ = served
    answer = _get(client, "/api/health").json()
    assert answer["contract"] == {"current": API_CONTRACT, "oldest_client": contract.OLDEST_CLIENT_CONTRACT}


@pytest.mark.parametrize("generation", [6, 7])
def test_pricing_auto_update_serves_previous_and_current_clients(served, generation):
    client, _, _ = served
    response = _get(client, "/api/pricing/auto-update", {CONTRACT_HEADER: str(generation)})
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


@pytest.mark.parametrize("path", ["/api/tasks", "/mcp", "/mcp/"])
def test_the_listener_refuses_incompatible_clients_before_mcp_or_business_routes(served, path):
    client, ledger, bus = served
    health = _get(client, "/api/health").json()
    response = _get(client, path, {CONTRACT_HEADER: "0"})
    assert response.status_code == 426
    refusal_body = response.json()
    assert refusal_body["provider"] == health["provider"] and health["provider"]["code_root"]
    assert refusal_body["service_version"] == health["version"]
    assert refusal_body["error"] == "contract_mismatch" and refusal_body["update"] == "client"
    assert _counted(ledger, bus)["0 refused|hook-or-mcp"] == 1


def test_health_answers_what_it_declares_to_the_interface_check(served):
    """The declared answer (I44) is not enforced on the route: this holds the route to it."""
    client, _, _ = served
    answer = HealthAnswer.model_validate(_get(client, "/api/health").json())
    assert answer.version == aiteam.__version__ and answer.task_count is None


def test_undeclared_and_in_window_requests_are_served_and_counted(served):
    """Undeclared requests pass untouched; the ledger keeps who declared what, refusals apart."""
    client, ledger, bus = served
    for headers in ({}, {"User-Agent": "Mozilla/5.0"}, {CONTRACT_HEADER: str(API_CONTRACT)},
                    {CONTRACT_HEADER: "0"}, {CONTRACT_HEADER: "0"}):
        _get(client, "/api/no-such-route", headers)
    assert _counted(ledger, bus) == {
        "undeclared|hook-or-mcp": 1, "undeclared|dashboard": 1, f"{API_CONTRACT}|hook-or-mcp": 1,
        "0 refused|hook-or-mcp": 2,
    }


def test_non_api_paths_are_neither_checked_nor_counted(served):
    client, ledger, bus = served
    assert _get(client, "/favicon.ico", {CONTRACT_HEADER: "0"}).status_code != 426
    assert _counted(ledger, bus) == {}


def test_a_refusal_is_logged_once_per_kind(served, caplog):
    client, _, _ = served
    with caplog.at_level("WARNING", logger=contract.__name__):
        for _ in range(3):
            _get(client, "/api/no-such-route", {CONTRACT_HEADER: "0"})
        _get(client, "/api/no-such-route", {CONTRACT_HEADER: "zero"})
    lines = [record.getMessage() for record in caplog.records if record.name == contract.__name__]
    assert len(lines) == 2 and "client_too_old" in lines[0] and "unreadable" in lines[1], lines
