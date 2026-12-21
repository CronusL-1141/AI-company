"""fleet_dispatch and scheduled wakes are retired; their history stays.

The MCP tool, the dispatch route, the scheduler routes and the center's wake claim
are gone. Databases keep ``scheduled_tasks`` and ``wake_sessions`` with whatever rows
they hold: nothing runs a schedule left enabled, nothing prunes wake history any
more (it cannot be rebuilt), and a center never takes in an older edge's pruning of
it. An edge that queued a scheduler write while offline still drains: the center
settles that write as refused (only writes RETIRED_WRITES lists; any other it has no
route for is retried) and carries out what follows. The conflict such a write met
is never flipped or sent again; one an older version left open closes on file when
flipped. Every outcome is read back from the database files.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import FastMCP

import aiteam.api.app as app_module
import aiteam.api.state_reaper as reaper_module
from aiteam.api import deps
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.state_reaper import StateReaper
from aiteam.clock import utc_now
from aiteam.ids import time_ordered_id
from aiteam.mcp._instructions import INSTRUCTIONS
from aiteam.mcp.tools import register_all
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import UTC_CLOCK_MARKER, close_db
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.sync import ledger
from aiteam.sync.center import Center
from aiteam.sync.intake import Intake
from aiteam.sync.protocol import SYNC_PROTOCOL
from aiteam.sync.routing import RETIRED_WRITES, RouteTable
from aiteam.sync.routing import retired as retired_write
from aiteam.sync.upload import Step
from aiteam.sync.worker import Worker, open_engine
from aiteam.types import LinkState, NodeMode, NodeRole, NodeStatus, SyncChange, SyncOperation, SyncSessionBatch

_STAMP = "%Y-%m-%d %H:%M:%S.%f"
CENTER, EDGE = "mini-c0de", "air-3f9c"

RETIRED_REQUESTS = [
    ("POST", "/api/fleet/dispatch", {"target_session_id": "s", "instruction": "advance"}),
    ("GET", "/api/scheduler", None),
    ("POST", "/api/scheduler", {"name": "tick", "interval_seconds": 300, "action_type": "wake_agent"}),
    ("POST", "/api/sync/wakes/claim", {"node_id": "air"}),
]

# The two tables as v1.18.2 created them (its .schema), before the features were retired.
V1_18_2_TABLES = """
CREATE TABLE scheduled_tasks (
	id VARCHAR(36) NOT NULL, team_id VARCHAR(36), name VARCHAR(200) NOT NULL, description TEXT NOT NULL,
	interval_seconds INTEGER NOT NULL, action_type VARCHAR(50) NOT NULL, action_config JSON NOT NULL,
	enabled BOOLEAN NOT NULL, last_run_at DATETIME, next_run_at DATETIME NOT NULL, created_at DATETIME NOT NULL,
	origin_node VARCHAR(64) DEFAULT '' NOT NULL, PRIMARY KEY (id)
);
CREATE TABLE wake_sessions (
	id VARCHAR(36) NOT NULL, scheduled_task_id VARCHAR(36) NOT NULL, agent_name VARCHAR(200) NOT NULL,
	team_id VARCHAR(36), started_at DATETIME NOT NULL, finished_at DATETIME, outcome VARCHAR(50) NOT NULL,
	triage_result TEXT, stdout_summary TEXT, exit_code INTEGER, consecutive_failures INTEGER NOT NULL,
	duration_seconds FLOAT NOT NULL, origin_node VARCHAR(64) DEFAULT '' NOT NULL, PRIMARY KEY (id)
);
CREATE INDEX ix_scheduled_tasks_team_id ON scheduled_tasks (team_id);
CREATE INDEX ix_wake_sessions_agent_name ON wake_sessions (agent_name);
CREATE INDEX ix_wake_sessions_scheduled_task_id ON wake_sessions (scheduled_task_id);
"""


def _sql(path: Path, statement: str, *params) -> list[tuple]:
    con = sqlite3.connect(path)
    try:
        rows = con.execute(statement, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def test_fleet_dispatch_is_no_longer_an_mcp_tool(monkeypatch) -> None:
    monkeypatch.delenv("AITEAM_TOOLSETS", raising=False)
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    mcp = FastMCP(name="retirement")
    register_all(mcp)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "fleet_dispatch" not in names and "agent_list" in names
    assert "fleet_dispatch" not in INSTRUCTIONS


@contextmanager
def _served(path: Path, monkeypatch) -> Iterator[tuple[StorageRepository, FastAPI]]:
    """The real app over the database at ``path``, every dependency singleton on it."""
    # The Dashboard's SPA fallback is GET-only: a write to an unknown /api path meets
    # it and answers 405 whatever the API layer says, so it is left out here.
    monkeypatch.setattr(app_module, "pick_dashboard_dist", lambda *_args, **_kwargs: None)
    loop = asyncio.new_event_loop()
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    loop.run_until_complete(repo.init_db())
    memory, bus = MemoryStore(repository=repo), EventBus(repo=repo)
    deps._repository, deps._memory_store, deps._event_bus = repo, memory, bus
    deps._manager = TeamManager(repository=repo, memory=memory)
    deps._hook_translator = HookTranslator(repo=repo, event_bus=bus)
    app = app_module.create_app()

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    try:
        yield repo, app
    finally:
        loop.run_until_complete(close_db())
        loop.close()
        deps._repository = deps._memory_store = deps._event_bus = deps._manager = deps._hook_translator = None


@pytest.fixture()
def api(tmp_path, monkeypatch):
    with _served(tmp_path / "api.db", monkeypatch) as (_, app):
        yield TestClient(app, base_url="http://127.0.0.1"), app


@pytest.mark.parametrize("request_", RETIRED_REQUESTS, ids=[f"{m} {p}" for m, p, _ in RETIRED_REQUESTS])
def test_retired_routes_answer_404(api, request_) -> None:
    client, _ = api
    method, path, body = request_
    assert client.request(method, path, json=body).status_code == 404


def test_the_route_table_holds_no_retired_route(api) -> None:
    _, app = api
    paths = set(app.openapi()["paths"])
    assert not {path for path in paths if path.startswith(("/api/scheduler", "/api/fleet"))}
    assert "/api/sync/wakes/claim" not in paths
    # A listed retired write never shadows a route still served.
    routes = RouteTable(app.routes)
    examples = [(method, template.replace("{task_id}", "t-1")) for method, template in RETIRED_WRITES]
    assert all(retired_write(*example) and routes.match(*example) is None for example in examples)


@pytest.fixture()
async def database(tmp_path: Path):
    path = tmp_path / "legacy.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repo.init_db()
    yield repo, path
    sync_context.set_baseline_owner("")
    await close_db()


def _legacy_rows(path: Path, now, origin: str = "") -> None:
    """A schedule left enabled and already due, and one wake recorded two months ago."""
    _sql(path, "INSERT INTO scheduled_tasks (id, team_id, name, description, interval_seconds, action_type, "
               "action_config, enabled, next_run_at, created_at) VALUES ('sched-1', 't', 'tick', '', 600, "
               "'wake_agent', '{\"agent_name\": \"a\"}', 1, ?, ?)",
         (now - timedelta(minutes=1)).strftime(_STAMP), (now - timedelta(days=90)).strftime(_STAMP))
    _sql(path, "INSERT INTO wake_sessions (id, scheduled_task_id, agent_name, team_id, started_at, finished_at, "
               "outcome, triage_result, stdout_summary, exit_code, consecutive_failures, duration_seconds, "
               "origin_node) VALUES ('wake-1', 'sched-1', 'a', 't', ?, ?, 'completed', '1 task', 'done', 0, 0, "
               "12.5, ?)",
         (now - timedelta(days=60)).strftime(_STAMP), (now - timedelta(days=60)).strftime(_STAMP), origin)


async def test_a_reap_cycle_leaves_legacy_schedules_and_wake_history_as_they_are(database, monkeypatch) -> None:
    repo, path = database
    # On the hour: the cycle's hourly housekeeping runs too.
    now = utc_now().replace(minute=0, second=0, microsecond=0)
    monkeypatch.setattr(reaper_module, "utc_now", lambda: now)

    async def idle(*_args, **_kwargs):
        return None

    # Steps that read this machine's transcripts and workflow journals.
    for step in ("_check_agent_liveness", "_backfill_agent_watermarks", "_remeasure_subagent_usage",
                 "_check_workflow_ingest"):
        monkeypatch.setattr(StateReaper, step, idle)
    _legacy_rows(path, now)
    before = {table: _sql(path, f"SELECT * FROM {table}") for table in ("scheduled_tasks", "wake_sessions")}

    await StateReaper(repo, EventBus(repo=repo))._reap_cycle_for_repo(repo)

    assert {table: _sql(path, f"SELECT * FROM {table}") for table in before} == before


async def test_an_upgrade_keeps_the_v1_18_2_tables_and_every_row(tmp_path: Path) -> None:
    path = tmp_path / "v1.18.2.db"
    con = sqlite3.connect(path)
    con.executescript(V1_18_2_TABLES)
    con.execute(f"PRAGMA user_version = {UTC_CLOCK_MARKER}")  # what v1.18.2 stamped
    con.close()
    _legacy_rows(path, utc_now(), origin="air-3f9c")
    tables = "('scheduled_tasks', 'wake_sessions')"
    schema = _sql(path, f"SELECT name, sql FROM sqlite_master WHERE tbl_name IN {tables} ORDER BY name")
    rows = {table: _sql(path, f"SELECT * FROM {table}") for table in ("scheduled_tasks", "wake_sessions")}

    await StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db()  # what the upgraded API does at start
    await close_db()

    assert _sql(path, f"SELECT name, sql FROM sqlite_master WHERE tbl_name IN {tables} AND type != 'trigger' "
                      "ORDER BY name") == schema
    assert {table: _sql(path, f"SELECT * FROM {table}") for table in rows} == rows
    assert _sql(path, "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'tasks'") == [(1,)]


async def test_the_center_keeps_wake_history_an_older_edge_prunes(database) -> None:
    """An edge still on v1.18.x prunes its wake history on the hour and sends the
    deletions up; the center takes the batch in but keeps those rows."""
    repo, path = database
    _legacy_rows(path, utc_now(), origin=EDGE)
    _sql(path, "INSERT INTO events (id, type, source, data, timestamp, origin_node) "
               "VALUES ('edge-event', 'cc.tool_use', 'test', '{}', '2026-11-15 08:00:00', ?)", EDGE)
    kept = _sql(path, "SELECT * FROM wake_sessions")
    batch = SyncSessionBatch(origin_node=EDGE, after=0, upto=2, snapshot=1, changes=[
        SyncChange(seq=1, table_name="wake_sessions", pk="wake-1", row=None),
        SyncChange(seq=2, table_name="events", pk="edge-event", row=None),
    ])

    ack = await Intake(repo.db_url, CENTER).apply(batch, pace=False)

    assert ack.cursor == 2 and ack.refused == 0
    assert _sql(path, "SELECT * FROM wake_sessions") == kept
    assert _sql(path, "SELECT count(*) FROM events WHERE id = 'edge-event'") == [(0,)]


# -- an edge queue holding a scheduler write from before the upgrade -------------------


@pytest.fixture()
def edge(tmp_path: Path, migrated_db):
    path = tmp_path / "edge.db"

    async def build() -> None:
        await StorageRepository(db_url=migrated_db(path)).init_db()
        await close_db()

    asyncio.run(build())
    engine = open_engine(str(path))
    with engine.begin() as conn:
        conn.exec_driver_sql(f"UPDATE sync_state SET capture = 3, node_id = '{EDGE}'")
        ledger.ensure_peer(conn)
    yield engine, path
    engine.dispose()


@pytest.fixture()
def center(tmp_path: Path, monkeypatch, edge):
    path = tmp_path / "center.db"
    with _served(path, monkeypatch) as (repo, app):
        _sql(path, "UPDATE sync_state SET capture = 1, node_id = ?", CENTER)
        sync_context.set_process_node(CENTER, "center", own_origins=(CENTER,))
        deps._center = Center.create(app, repo, CENTER)
        try:
            yield TestClient(app, base_url="http://127.0.0.1"), path
        finally:
            deps._center = None
            sync_context.set_process_node("", "standalone")
            sync_context.set_baseline_owner("")


def _queued(engine, method: str, path: str, body: dict) -> str:
    """An operation the edge queued while offline, as v1.18.2 queued it."""
    op = SyncOperation(op_id=time_ordered_id(), origin_node=EDGE, hlc="", method=method, path=path,
                       body=json.dumps(body), headers={"content-type": "application/json"},
                       sync_protocol=SYNC_PROTOCOL)
    with engine.begin() as conn:
        return ledger.record(conn, op).op_id


def _worker(engine, client: TestClient) -> Worker:
    """The edge's real worker, its requests answered by the center's real app."""
    def to_center(request: httpx.Request) -> httpx.Response:
        answer = client.request(request.method, request.url.path, params=dict(request.url.params),
                                content=request.content, headers={"content-type": "application/json"})
        return httpx.Response(answer.status_code, content=answer.content)

    return Worker(engine, httpx.Client(transport=httpx.MockTransport(to_center), base_url="http://center"),
                  node_id=EDGE)


def test_a_queued_scheduler_write_settles_and_the_queue_behind_it_drains(edge, center) -> None:
    engine, edge_path = edge
    client, center_path = center
    _sql(edge_path, "INSERT INTO events (id, type, source, data, timestamp, origin_node) "
                    "VALUES ('edge-event', 'cc.tool_use', 'test', '{}', '2026-11-15 08:00:00', ?)", EDGE)
    retired = _queued(engine, "POST", "/api/scheduler",
                      {"name": "tick", "interval_seconds": 3600, "action_type": "wake_agent"})
    after = _queued(engine, "POST", "/api/projects", {"name": "after", "root_path": "/work/after"})

    assert _worker(engine, client).replay() is Step.DONE

    assert _sql(edge_path, "SELECT op_id, state FROM sync_outbox ORDER BY hlc") == [
        (retired, "conflict"), (after, "acked")]
    assert _sql(center_path, "SELECT name FROM projects WHERE root_path = '/work/after'") == [("after",)]
    assert _sql(center_path, "SELECT origin_node FROM events WHERE id = 'edge-event'") == [(EDGE,)]
    # Kept on file, decided by rule: nothing for the user to decide, so the center stays healthy.
    assert _sql(center_path, "SELECT status, rule, method, path FROM sync_conflicts WHERE op_id = ?", retired) == [
        ("auto", "route_gone", "POST", "/api/scheduler")]
    assert _sql(center_path, "SELECT count(*) FROM sync_conflicts WHERE status = 'pending'") == [(0,)]
    envelope = _sql(edge_path, "SELECT envelope FROM sync_outbox WHERE op_id = ?", retired)[0][0]
    again = client.post("/api/sync/ops", content=envelope, headers={"content-type": "application/json"})
    assert again.status_code == 200 and again.json()["replayed"] and again.json()["outcome"] == "conflict"
    # The same write forwarded online: the caller gets the 404 itself, nothing is kept as a conflict.
    forward = SyncOperation.model_validate_json(envelope).model_copy(
        update={"op_id": time_ordered_id(), "mode": "forward"})
    answer = client.post("/api/sync/ops", content=forward.model_dump_json(),
                         headers={"content-type": "application/json"})
    assert (answer.json()["outcome"], answer.json()["status_code"]) == ("rejected", 404)
    assert _sql(center_path, "SELECT count(*) FROM sync_conflicts WHERE op_id = ?", forward.op_id) == [(0,)]
    assert _sql(center_path, "SELECT count(*) FROM sync_op_receipts") == [(3,)]


def test_only_a_listed_retired_write_settles_any_other_unrouted_write_is_retried(edge, center) -> None:
    """The center may lack a route only for now (a newer edge, a center not yet
    updated): such a write stays queued and is sent again, nothing is recorded for it.
    A write RETIRED_WRITES lists settles for good."""
    engine, edge_path = edge
    client, center_path = center
    unrouted = ("POST", "/api/projects/p-1/archive")
    assert deps._center.operations.routes.match(*unrouted) is None and not retired_write(*unrouted)
    gone = _queued(engine, "PUT", "/api/scheduler/sched-1", {"enabled": False})
    later = _queued(engine, *unrouted, {"reason": "a route this center does not have yet"})
    behind = _queued(engine, "POST", "/api/projects", {"name": "behind", "root_path": "/work/behind"})

    worker = _worker(engine, client)
    assert worker.replay() is Step.WAITING
    assert worker.replay() is Step.WAITING  # retried, not settled
    assert _sql(edge_path, "SELECT op_id, state, attempts FROM sync_outbox ORDER BY hlc") == [
        (gone, "conflict", 0), (later, "pending", 2), (behind, "pending", 0)]
    assert "503" in _sql(edge_path, "SELECT last_error FROM sync_outbox WHERE op_id = ?", later)[0][0]
    assert _sql(center_path, "SELECT op_id FROM sync_op_receipts") == [(gone,)]
    assert _sql(center_path, "SELECT op_id, rule FROM sync_conflicts") == [(gone, "route_gone")]
    assert _sql(center_path, "SELECT count(*) FROM projects WHERE root_path = '/work/behind'") == [(0,)]


# -- conflicts a retired write met: kept on file, never flipped or sent again ----------


def test_the_conflict_a_retired_write_met_is_never_flipped_or_sent_again(edge, center) -> None:
    """An attached edge never drains: the user is told at once, in one briefing."""
    engine, edge_path = edge
    client, center_path = center
    _sql(edge_path, "UPDATE sync_peers SET link = ?", LinkState.ATTACHED.value)
    _queued(engine, "POST", "/api/scheduler", {"name": "tick", "interval_seconds": 3600})
    _queued(engine, "PUT", "/api/scheduler/sched-1", {"enabled": False})
    _worker(engine, client).cycle(probe=False)
    assert _sql(edge_path, "SELECT state FROM sync_outbox") == [("conflict",), ("conflict",)]
    ((briefing, description),) = _sql(center_path, "SELECT id, description FROM leader_briefings")
    assert "已退役" in description and "无法翻转" in description
    assert _sql(center_path, "SELECT DISTINCT batch FROM sync_conflicts") == [(briefing,)]

    conflict_id = _sql(center_path, "SELECT id FROM sync_conflicts")[0][0]
    flipped = client.post(f"/api/sync/conflicts/{conflict_id}/flip")
    preferred = client.post("/api/sync/conflicts/prefer", json={"node_id": EDGE})
    assert flipped.status_code == 200 and flipped.json()["status"] == "auto"
    assert [c["status"] for c in preferred.json()["items"]] == ["auto", "auto"]
    # Sending them again would meet 404 and turn them back to pending.
    rows = _sql(center_path, "SELECT status, rule, resolved_at IS NOT NULL FROM sync_conflicts")
    assert rows == [("auto", "route_gone", 1)] * 2


def _older_conflict(db: Path, **fields) -> str:
    """A conflict as an older center recorded it, on a write since retired."""
    row = {"id": time_ordered_id(), "op_id": time_ordered_id(), "loser_node": EDGE, "table_name": "", "pk": "",
           "field": "", "winner": None, "loser": None, "winner_hlc": "", "detail": "", "batch": "b-old",
           "created_at": "2026-11-20 08:00:00.000000", **fields}
    columns = ", ".join(row)
    _sql(db, f"INSERT INTO sync_conflicts ({columns}) VALUES ({', '.join('?' * len(row))})", *row.values())
    return row["id"]


def test_conflicts_an_older_center_kept_on_retired_writes_can_be_cleared(center, monkeypatch) -> None:
    client, center_path = center
    monkeypatch.setattr(deps, "_sync_node", NodeStatus(role=NodeRole.CENTER, mode=NodeMode.SYNCING, origin=CENTER))
    whole = _older_conflict(center_path, method="POST", path="/api/scheduler", rule="http_422", status="pending",
                            loser=json.dumps({"name": "tick"}), detail='{"detail": "interval too short"}')
    field = _older_conflict(center_path, method="PUT", path="/api/scheduler/sched-1", rule="lww", status="auto",
                            table_name="scheduled_tasks", pk="sched-1", field="enabled",
                            winner="true", loser="false", winner_hlc="0000000001-0000-mini-c0de")
    problems = client.get("/api/sync/status").json()["problems"]
    assert any("1 处同步冲突待用户处理" in p and "已退役" in p for p in problems)

    for conflict_id in (whole, field):
        answer = client.post(f"/api/sync/conflicts/{conflict_id}/flip")
        assert answer.status_code == 200 and answer.json()["status"] == "auto"
    rows = _sql(center_path, "SELECT id, status, resolved_at IS NOT NULL, detail FROM sync_conflicts ORDER BY id")
    assert [(i, s, r) for i, s, r, _ in rows] == sorted([(whole, "auto", 1), (field, "auto", 1)])
    assert all("已退役" in detail for *_, detail in rows)
    assert "interval too short" in dict((i, d) for i, *_, d in rows)[whole]  # the older detail is kept
    status = client.get("/api/sync/status").json()
    assert status["pending_conflicts"] == 0 and not any("冲突" in p for p in status["problems"])


def test_a_retired_write_is_not_told_in_a_briefing_about_to_expire(edge, center) -> None:
    """Pending briefings expire after 14 days, taking what they list off the pending list."""
    engine, edge_path = edge
    client, center_path = center
    old = client.post("/api/leader-briefings", json={
        "title": "older", "tags": ["sync-conflict", f"sync-route-gone:{EDGE}"]}).json()["id"]
    nearly = (utc_now() - timedelta(days=13, hours=23)).strftime(_STAMP)
    _sql(center_path, "UPDATE leader_briefings SET created_at = ? WHERE id = ?", nearly, old)
    _sql(edge_path, "UPDATE sync_peers SET link = ?", LinkState.ATTACHED.value)
    _queued(engine, "POST", "/api/scheduler", {"name": "tick", "interval_seconds": 3600})
    _worker(engine, client).cycle(probe=False)
    ((batch,),) = _sql(center_path, "SELECT batch FROM sync_conflicts")
    assert batch != old and _sql(center_path, "SELECT status FROM leader_briefings WHERE id = ?", batch) == [
        ("pending",)]
