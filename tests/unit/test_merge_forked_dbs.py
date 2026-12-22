"""The one-time merge of two forked OS databases (scripts/merge_forked_dbs.py).

One snapshot (built with the real init_db and ORM rows) is copied into an edge and a
center database, each changes its copy after the fork, and the script merges them.
Every assertion reads the merged database through a fresh connection: what counts is
what was written, not what the merge said it would write.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from compressed_rows import compress_rows
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from aiteam.api.deps import get_repository
from aiteam.compressed_text import decode
from aiteam.database_path import sqlite_url
from aiteam.storage.connection import close_db
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    AccountPlanSnapshotModel,
    AccountPlanSummaryModel,
    AgentActivityModel,
    AgentModel,
    CodexUsageChargeModel,
    CodexUsageObservationModel,
    CodexUsageSourceCursorModel,
    EventModel,
    GovernanceLeaseModel,
    MeetingModel,
    MemoryModel,
    PricingUsageBucketModel,
    ProjectModel,
    ReportModel,
    TaskMemoModel,
    TaskModel,
    TeamModel,
    UsageImportModel,
    UsageSourceAliasModel,
    UsageTimeBucketModel,
)
from aiteam.storage.repository import StorageRepository
from aiteam.sync.merge import STATUS_RANKS
from aiteam.sync.tables import LOCAL_TABLES, SHARED_TABLES
from aiteam.types import NodeIdentity, NodeRole

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("merge_forked_dbs", ROOT / "scripts" / "merge_forked_dbs.py")
assert _spec and _spec.loader
mf = importlib.util.module_from_spec(_spec)
sys.modules["merge_forked_dbs"] = mf  # dataclasses look their module up while being defined
_spec.loader.exec_module(mf)

CENTER_NODE = "mini-3f9c"
PROJECT = "11111111-0000-0000-0000-000000000001"
GONE, KEPT = "22222222-0000-0000-0000-000000000001", "22222222-0000-0000-0000-000000000002"


def at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 11, 15, hour, minute, second, tzinfo=UTC)


FORK = at(9, 1, 24)


def _put(db: Path, *rows: object) -> None:
    engine = create_engine(f"sqlite:///{db}")
    with Session(engine) as session:
        session.add_all(rows)
        session.commit()
    engine.dispose()


def _sql(db: Path, statement: str, params: tuple = ()) -> None:
    con = sqlite3.connect(db)
    con.execute(statement, params)
    con.commit()
    con.close()


def _task(task_id: str, *, status: str = "pending", revision: int = 1, created_at: datetime = at(8),
          project: str = PROJECT) -> TaskModel:
    return TaskModel(id=task_id, title="原标题", status=status, project_id=project, created_at=created_at,
                     config={"task_management": {"revision": revision}})


def _observation(seq: int, saved: datetime, source: str) -> CodexUsageObservationModel:
    return CodexUsageObservationModel(observation_id=f"obs-{source}-{seq}", source_namespace="ns", source_id=source,
                                      saved_at=saved, payload={"n": seq}, seq=seq, kind="ledger")


def _snapshot(snapshot_id: str, observed: datetime, position: int) -> AccountPlanSnapshotModel:
    return AccountPlanSnapshotModel(id=snapshot_id, account_key="a" * 64, observed_at=observed,
                                    payload={"snapshot_id": snapshot_id, "activity_journal_seq": position})


@pytest.fixture(scope="module")
def snapshot_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The database both machines started from."""
    path = tmp_path_factory.mktemp("snapshot") / "aiteam.db"

    async def build() -> None:
        await StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db()
        await close_db()

    asyncio.run(build())
    _put(path,
         ProjectModel(id=PROJECT, name="p", root_path="/p", created_at=at(8), updated_at=at(8)),
         _task("t-conflict", revision=3), _task("t-done", status="running"),
         TaskMemoModel(id="memo-base", task_id="t-conflict", project_id=PROJECT, content="基线", created_at=at(8)),
         MemoryModel(id="mem-keep", scope="project", scope_id=PROJECT, content="留着", created_at=at(8)),
         MemoryModel(id="mem-gone", scope="project", scope_id=PROJECT, content="中心删了", created_at=at(8)),
         MemoryModel(id="mem-revived", scope="project", scope_id=PROJECT, content="边缘删了", created_at=at(8)),
         MemoryModel(id="mem-twice", scope="project", scope_id=PROJECT, content="两边都失效", created_at=at(8)),
         MeetingModel(id="meet", team_id="team-air", topic="t", status="active", participants=["a"],
                      project_id=PROJECT, created_at=at(8)),
         *[row for project in (GONE, KEPT) for row in (
             ProjectModel(id=project, name=project[-1], root_path=f"/{project}", created_at=at(8), updated_at=at(8)),
             _task(f"task-{project[-1]}", project=project),
             ReportModel(id=f"report-{project[-1]}", project_id=project, topic="t", created_at=at(8)))],
         ReportModel(id="report-gone", project_id=PROJECT, topic="中心删了", created_at=at(8)),
         TeamModel(id="team-air", name="session-aaaa", status="active", created_at=at(8), updated_at=at(8)),
         TeamModel(id="team-resumed", name="session-bbbb", status="active", created_at=at(8), updated_at=at(8)),
         AgentModel(id="agent-air", team_id="team-air", name="a", role="leader", status="busy",
                    created_at=at(8), last_active_at=at(8)),
         AgentModel(id="agent-resumed", team_id="team-resumed", name="b", role="leader", status="busy",
                    created_at=at(8), last_active_at=at(8)),
         EventModel(id="ev-old", type="x", source="s", timestamp=at(8)),
         EventModel(id="ev-fork", type="x", source="s", timestamp=FORK),
         *[_observation(seq, at(8, seq), "air-src") for seq in (1, 2, 3)],
         _snapshot("snap-base", at(8, 5), 3),
         CodexUsageSourceCursorModel(source_id="cursor-air", source_namespace="ns", revision=1, payload={}),
         AccountPlanSummaryModel(account_key="a" * 64, kind="plan", payload={}, updated_at=at(8)),
         GovernanceLeaseModel(id="governance", holder="api-1", expires_at="x", updated_at="x"))
    return path


def _fork(snapshot: Path, tmp_path: Path) -> tuple[Path, Path]:
    edge, center = tmp_path / "air.db", tmp_path / "mini.db"
    shutil.copyfile(snapshot, edge)
    shutil.copyfile(snapshot, center)
    return edge, center


def _diverge(edge: Path, center: Path) -> None:
    """What each machine did after the fork."""
    _sql(edge, "UPDATE tasks SET status = 'completed', completed_at = ?, result = 'Air 完成', config = ? "
               "WHERE id = 't-conflict'",
         ("2026-11-15 10:20:00.000000", json.dumps({"task_management": {"revision": 4}})))
    _sql(edge, "UPDATE tasks SET status = 'completed', result = 'Air 的结果', config = ? WHERE id = 't-done'",
         (json.dumps({"task_management": {"revision": 2}}),))
    _sql(edge, "UPDATE agents SET last_active_at = ?, status = 'busy' WHERE id = 'agent-air'",
         ("2026-11-15 10:10:00.000000",))
    _sql(edge, "UPDATE agents SET status = 'offline' WHERE id = 'agent-resumed'")  # the edge's reaper
    _sql(edge, "DELETE FROM memories WHERE id = 'mem-revived'")
    _sql(edge, "UPDATE memories SET accessed_at = ? WHERE id = 'mem-keep'", ("2026-11-15 10:00:00.000000",))
    _sql(edge, "UPDATE memories SET invalid_at = ?, invalidated_by = 'by-air' WHERE id = 'mem-twice'",
         ("2026-11-15 10:10:00.000000",))
    _sql(edge, "UPDATE meetings SET participants = ? WHERE id = 'meet'", (json.dumps(["a", "air"]),))
    _put(edge, _task("t-air-new", created_at=at(10, 5)),
         TaskMemoModel(id="memo-air", task_id="t-conflict", project_id=PROJECT, content="Air 写的",
                       created_at=at(10, 6)),
         EventModel(id="ev-air", type="x", source="s", timestamp=at(10, 10)),
         AgentActivityModel(id="act-air", agent_id="agent-air", session_id="s-a", tool_name="Bash",
                            timestamp=at(10, 10)),
         *[_observation(seq, at(10, seq), "air-src") for seq in (4, 5)],
         _snapshot("snap-air", at(10, 2), 5))

    _sql(center, "UPDATE tasks SET status = 'running', started_at = ?, title = 'mini 标题', config = ? "
                 "WHERE id = 't-conflict'", ("2026-11-15 10:15:00.000000",
                                             json.dumps({"task_management": {"revision": 5}})))
    _sql(center, "UPDATE tasks SET status = 'completed', result = 'mini 的结果', config = ? WHERE id = 't-done'",
         (json.dumps({"task_management": {"revision": 3}}),))
    _sql(center, "UPDATE agents SET status = 'offline' WHERE id = 'agent-air'")  # the center's reaper
    _sql(center, "UPDATE agents SET last_active_at = ? WHERE id = 'agent-resumed'", ("2026-11-15 10:40:00.000000",))
    _sql(center, "UPDATE teams SET summary = '在 mini 上继续' WHERE id = 'team-resumed'")
    _sql(center, "UPDATE memories SET invalid_at = ? WHERE id = 'mem-revived'", ("2026-11-15 10:50:00.000000",))
    _sql(center, "DELETE FROM memories WHERE id = 'mem-gone'")
    _sql(center, "UPDATE memories SET accessed_at = ? WHERE id = 'mem-keep'", ("2026-11-15 11:00:00.000000",))
    _sql(center, "UPDATE memories SET invalid_at = ?, invalidated_by = 'by-mini' WHERE id = 'mem-twice'",
         ("2026-11-15 10:05:00.000000",))
    _sql(center, "UPDATE meetings SET participants = ?, status = 'concluded', concluded_at = ? WHERE id = 'meet'",
         (json.dumps(["a", "mini"]), "2026-11-15 10:20:00.000000"))
    _sql(center, "DELETE FROM reports WHERE id = 'report-gone'")
    _sql(center, "UPDATE governance_lease SET holder = 'api-2'")
    _put(center, _task("t-mini-new", created_at=at(10, 7)),
         TaskMemoModel(id="memo-mini", task_id="t-mini-new", project_id=PROJECT, content="mini 写的",
                       created_at=at(10, 8)),
         TeamModel(id="team-mini", name="session-cccc", status="active", created_at=at(10, 8), updated_at=at(10, 8)),
         AgentModel(id="agent-mini", team_id="team-mini", name="c", role="leader", status="busy",
                    created_at=at(10, 8), last_active_at=at(10, 30)),
         AgentActivityModel(id="act-mini", agent_id="agent-mini", session_id="s-c", tool_name="Read",
                            timestamp=at(10, 30)),
         EventModel(id="ev-mini", type="x", source="s", timestamp=at(10, 30)),
         *[_observation(seq, at(10, seq), "mini-src") for seq in (4, 5, 6)],
         _snapshot("snap-mini", at(10, 9), 5), _snapshot("snap-mini-early", at(10, 1), 3),
         CodexUsageSourceCursorModel(source_id="cursor-mini", source_namespace="ns", revision=1, payload={}))


def _node_file(path: Path) -> Path:
    path.write_text(NodeIdentity(node_id=CENTER_NODE, role=NodeRole.CENTER, hardware_uuid="X").model_dump_json())
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(edge: Path, center: Path, out: Path, *extra: str) -> int:
    return mf.main(["--edge", str(edge), "--center", str(center), "--out-dir", str(out), *extra])


def _read(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture()
def merged(snapshot_db: Path, tmp_path: Path) -> tuple[Path, dict]:
    """A dry run of the full scenario: the merged database and its report."""
    edge, center = _fork(snapshot_db, tmp_path)
    _diverge(edge, center)
    before = (_sha(edge), _sha(center))
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == 0
    assert (_sha(edge), _sha(center)) == before, "the inputs must never be written"
    report = json.loads((out / "preview" / "merged.report.json").read_text(encoding="utf-8"))
    return out / "preview" / "merged.db", report


def test_the_fork_time_is_the_last_event_both_hold(merged) -> None:
    _, report = merged
    assert datetime.fromisoformat(report["fork_at"]) == FORK


def test_rows_of_both_sides_are_kept_and_the_centers_carry_its_node(merged) -> None:
    db, _ = merged
    origins = dict(_read(db, "SELECT id, origin_node FROM tasks WHERE project_id = ?", (PROJECT,)))
    assert origins == {"t-conflict": "", "t-done": "", "t-air-new": "", "t-mini-new": CENTER_NODE}
    assert dict(_read(db, "SELECT id, origin_node FROM events")) == {
        "ev-old": "", "ev-fork": "", "ev-air": "", "ev-mini": CENTER_NODE}
    assert dict(_read(db, "SELECT id, origin_node FROM teams WHERE id = 'team-mini'")) == {"team-mini": CENTER_NODE}
    assert dict(_read(db, "SELECT id, origin_node FROM agent_activities")) == {"act-air": "", "act-mini": CENTER_NODE}
    assert {row[0] for row in _read(db, "SELECT id FROM task_memos")} >= {"memo-base", "memo-air", "memo-mini"}


def test_a_task_both_changed_is_merged_by_the_sync_rules(merged) -> None:
    db, report = merged
    status, title, result, config = _read(
        db, "SELECT status, title, result, config FROM tasks WHERE id = 't-conflict'")[0]
    # The status further along wins with its companions; the title goes to the later writer
    # (more revisions); a row equal to neither side gets a revision past both.
    assert (status, title, result) == ("completed", "mini 标题", "Air 完成")
    assert json.loads(config)["task_management"]["revision"] == 6
    lost = {(c["field"], c["winner"], c["loser_value"], c["rule"]) for c in report["conflicts"]
            if c["table"] == "tasks" and c["pk"] == "t-conflict"}
    assert ("status", "edge", "running", "status_rank") in lost
    assert ("title", CENTER_NODE, "原标题", "last_writer") in lost


def test_two_completions_keep_one_result_and_file_the_other_as_a_memo(merged) -> None:
    db, report = merged
    assert _read(db, "SELECT result FROM tasks WHERE id = 't-done'") == [("mini 的结果",)]
    memos = _read(db, "SELECT content, author, memo_type FROM task_memos WHERE task_id = 't-done'")
    assert len(memos) == 1 and "Air 的结果" in memos[0][0] and memos[0][1:] == ("sync", "issue")
    assert report["memos"][0]["loser"] == "edge"


def test_a_session_row_follows_the_machine_it_last_ran_on(merged) -> None:
    db, _ = merged
    resumed = _read(db, "SELECT status, last_active_at, origin_node FROM agents WHERE id = 'agent-resumed'")
    assert resumed == [("busy", "2026-11-15 10:40:00.000000", CENTER_NODE)]
    assert _read(db, "SELECT summary, origin_node FROM teams WHERE id = 'team-resumed'") == [
        ("在 mini 上继续", CENTER_NODE)]
    # The center's reaper marking the edge's running agent offline is governance, not activity.
    assert _read(db, "SELECT status, origin_node FROM agents WHERE id = 'agent-air'") == [("busy", "")]


def test_the_centers_journal_is_renumbered_after_the_edges_and_positions_follow(merged) -> None:
    db, report = merged
    rows = _read(db, "SELECT observation_id, seq, origin_seq, origin_node FROM codex_usage_observations ORDER BY seq")
    assert [row[1] for row in rows] == list(range(1, 9))
    assert rows[5:] == [("obs-mini-src-4", 6, None, CENTER_NODE), ("obs-mini-src-5", 7, None, CENTER_NODE),
                        ("obs-mini-src-6", 8, None, CENTER_NODE)]
    positions = {sid: json.loads(payload)["activity_journal_seq"]
                 for sid, payload in _read(db, "SELECT id, payload FROM account_plan_snapshots")}
    # The center's position 5 was its own fifth fact (now 7); position 3 lay in the
    # snapshot, which is not the center's partition: it starts after the edge's facts.
    assert positions == {"snap-base": 3, "snap-air": 5, "snap-mini": 7, "snap-mini-early": 5}
    assert report["renumbering"]["codex_usage_observations"]["center_new"] == [6, 8]


def test_the_amounts_of_both_sides_are_kept_each_under_its_own_node(snapshot_db: Path, tmp_path: Path) -> None:
    """Neither side prices or adds up the other's usage: what both had settled before the merge stands."""
    edge, center = _fork(snapshot_db, tmp_path)
    for db, thread, amount in ((edge, "air-thread", 5), (center, "mini-thread", 7)):
        _put(db, CodexUsageChargeModel(response_id=f"r-{thread}", source_id=thread, occurred_at=at(10), status="priced",
                                       model="m", tier_basis="logged", service_tier="default", amount_pico_usd=amount),
             PricingUsageBucketModel(source_id=thread, bucket_epoch=int(at(10).timestamp()), model="m",
                                     service_tier="default", amount_pico_usd=amount, priced_requests=1,
                                     assumed_tier_requests=0))
    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    assert _read(merged_db, "SELECT source_id, amount_pico_usd, priced_requests, origin_node "
                            "FROM pricing_usage_buckets ORDER BY 1") == [
        ("air-thread", 5, 1, ""), ("mini-thread", 7, 1, CENTER_NODE)]
    assert _read(merged_db, "SELECT source_id, amount_pico_usd FROM codex_usage_charges ORDER BY 1") == [
        ("air-thread", 5), ("mini-thread", 7)]


def test_merge_keeps_imported_buckets_under_the_original_computers(snapshot_db: Path, tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    edge_computer, center_computer = "a" * 64, "b" * 64
    for db, computer, thread, requests, amount in (
        (edge, edge_computer, "edge-import", 2, 5),
        (center, center_computer, "center-import", 3, 7),
    ):
        key = dict(source_id=thread, bucket_epoch=int(at(10).timestamp()), model="example", service_tier="default")
        origin = f"import:{computer}"
        _put(
            db,
            UsageTimeBucketModel(**key, requests=requests, harness="codex", measured_at=at(10), origin_node=origin),
            PricingUsageBucketModel(**key, amount_pico_usd=amount, priced_requests=requests,
                                    assumed_tier_requests=0, origin_node=origin),
        )

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    assert _read(merged_db, "SELECT source_id, requests, origin_node FROM usage_time_buckets ORDER BY 1") == [
        ("center-import", 3, f"import:{center_computer}"), ("edge-import", 2, f"import:{edge_computer}")]
    assert _read(merged_db, "SELECT source_id, amount_pico_usd, priced_requests, origin_node "
                            "FROM pricing_usage_buckets ORDER BY 1") == [
        ("center-import", 7, 3, f"import:{center_computer}"), ("edge-import", 5, 2, f"import:{edge_computer}")]


def _bucket_rows(
    source: str, requests: int, origin: str, tier: str = "default", *, minute: int = 0,
    priced: bool = True, project: str | None = None, harness: str = "codex",
) -> list[UsageTimeBucketModel | PricingUsageBucketModel]:
    moment = at(10) + timedelta(minutes=minute)
    key = dict(source_id=source, bucket_epoch=int(moment.timestamp()), model="example", service_tier=tier)
    rows: list[UsageTimeBucketModel | PricingUsageBucketModel] = [UsageTimeBucketModel(
        **key, requests=requests, harness=harness, measured_at=moment, origin_node=origin, project_id=project,
    )]
    if priced:
        rows.append(PricingUsageBucketModel(**key, amount_pico_usd=requests * 100, priced_requests=requests,
                                            assumed_tier_requests=0, origin_node=origin))
    return rows


def _import_record(
    computer: str, name: str, exported: datetime, requests: int, *, complete: bool = True, **projects: str,
) -> UsageImportModel:
    return UsageImportModel(
        computer_id=computer, name=name, exported_at=exported, imported_at=at(11), file_sha256="1" * 64,
        requests=requests, first_bucket=int(at(10).timestamp()), last_bucket=int(at(10).timestamp()),
        projects={key: {"name": label, "project_id": None, "manual": False, "scope_id": f"remote-{key}"}
                  for key, label in projects.items()},
        first_catalog=None, complete=complete,
    )


def _bucket_rows_on_disk(database: Path) -> tuple[list[tuple], list[tuple]]:
    return (
        _read(database, "SELECT source_id, service_tier, requests, origin_node FROM usage_time_buckets ORDER BY 1, 2"),
        _read(database, "SELECT source_id, service_tier, amount_pico_usd, origin_node "
                        "FROM pricing_usage_buckets ORDER BY 1, 2"),
    )


async def test_merge_settles_whole_imported_quarters_and_keeps_them_removable(snapshot_db, tmp_path, monkeypatch):
    # One computer exported twice, and the other two each have their own imported usage.
    edge, center = _fork(snapshot_db, tmp_path)
    shared, edge_only, center_only = "a" * 64, "b" * 64, "c" * 64
    shared_origin, edge_origin, center_origin = (f"import:{computer}" for computer in (shared, edge_only, center_only))
    _put(edge,
         _import_record(shared, "Older copy", at(10, 30), 64, old="Earlier project"),
         _import_record(edge_only, "Portable computer", at(10, 30), 2),
         *_bucket_rows("updated", 3, shared_origin, "fast"),
         *_bucket_rows("updated", 4, shared_origin, "default"),
         *_bucket_rows("earlier", 2, shared_origin, minute=-15, project="old"),
         *_bucket_rows("two-imports", 2, edge_origin, "fast"),
         *_bucket_rows("edge-measured", 5, "synced-node"),
         *_bucket_rows("center-measured", 55, shared_origin, "fast"))
    _put(center,
         _import_record(shared, "Newer copy", at(10, 45), 7, new="Later project"),
         _import_record(center_only, "Office computer", at(10, 45), 74),
         *_bucket_rows("updated", 7, shared_origin, "", priced=False, project="new"),
         *_bucket_rows("earlier", 4, center_origin, minute=-15),
         *_bucket_rows("two-imports", 8, center_origin),
         *_bucket_rows("office", 12, center_origin, minute=15),
         *_bucket_rows("edge-measured", 50, center_origin, "fast"),
         *_bucket_rows("center-measured", 6, ""))

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    measured_usage = [("center-measured", "default", 6, CENTER_NODE), ("edge-measured", "default", 5, "synced-node")]
    measured_prices = [
        ("center-measured", "default", 600, CENTER_NODE), ("edge-measured", "default", 500, "synced-node"),
    ]
    assert _bucket_rows_on_disk(merged_db) == (
        sorted([*measured_usage, ("earlier", "default", 4, center_origin), ("office", "default", 12, center_origin),
                ("two-imports", "fast", 2, edge_origin), ("updated", "", 7, shared_origin)]),
        sorted([*measured_prices, ("earlier", "default", 400, center_origin),
                ("office", "default", 1200, center_origin), ("two-imports", "fast", 200, edge_origin)]),
    )

    from aiteam.api.routes import usage, usage_transfer

    monkeypatch.setattr(usage, "utc_now", lambda: at(11))
    repo = StorageRepository(db_url=sqlite_url(merged_db))
    app = FastAPI()
    app.include_router(usage.router)
    app.include_router(usage_transfer.router)
    app.dependency_overrides[get_repository] = lambda: repo
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            listed = await client.get("/api/usage/imports")
            assert listed.status_code == 200, listed.text
            by_computer = {row["computer_id"]: row for row in listed.json()["data"]}
            assert {key: (row["name"], row["requests"]) for key, row in by_computer.items()} == {
                shared: ("Newer copy", 7), edge_only: ("Portable computer", 2), center_only: ("Office computer", 16),
            }
            assert [project["name"] for project in by_computer[shared]["projects"]] == ["Later project"]
            saved_ranges = _read(merged_db, "SELECT first_bucket, last_bucket FROM usage_imports WHERE computer_id = ?",
                                 (shared,))
            assert saved_ranges == [(int(at(10).timestamp()), int(at(10).timestamp()))]
            series = await client.get(
                "/api/usage/series", params={"span": 7, "group_by": "node", "origin": center_origin},
            )
            for computer in by_computer:
                removed = await client.delete(f"/api/usage/imports/{computer}")
                assert removed.status_code == 200, removed.text
            listed = await client.get("/api/usage/imports")
            assert listed.status_code == 200 and listed.json()["data"] == []
    finally:
        await engine_pool.get_engine(repo.db_url).dispose()

    assert _bucket_rows_on_disk(merged_db) == (measured_usage, measured_prices)
    assert series.status_code == 200, series.text
    data = series.json()["data"]
    (group,) = data["groups"]
    assert group["key"] == f"node:{center_origin}"
    assert sum(bucket["values"].get(group["key"], {}).get("requests", 0) for bucket in data["buckets"]) == 16


@pytest.mark.parametrize(
    ("edge_complete", "center_complete", "center_exported_at", "winner"),
    [
        pytest.param(True, True, at(10, 15), "Edge", id="older"),
        pytest.param(True, True, at(10, 30), "Edge", id="tied"),
        pytest.param(True, False, at(10, 45), "Edge", id="newer-incomplete"),
        pytest.param(False, True, at(10, 15), "Center", id="older-complete"),
        pytest.param(False, False, at(10, 45), "Center", id="both-incomplete"),
    ],
)
def test_same_computer_keeps_only_the_selected_export(
    snapshot_db, tmp_path, edge_complete, center_complete, center_exported_at, winner,
):
    edge, center = _fork(snapshot_db, tmp_path)
    computer = "a" * 64
    origin = f"import:{computer}"
    _put(edge, _import_record(computer, "Edge", at(10, 30), 7, complete=edge_complete, edge="Edge project"),
         *_bucket_rows("common", 4, origin, "fast"), *_bucket_rows("edge-only", 3, origin, minute=15))
    _put(center, _import_record(computer, "Center", center_exported_at, 7, complete=center_complete,
                                center="Center project"),
         *_bucket_rows("common", 2, origin), *_bucket_rows("center-only", 5, origin, minute=30))

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    if winner == "Edge":
        usage = [("common", "fast", 4, origin), ("edge-only", "default", 3, origin)]
        prices = [("common", "fast", 400, origin), ("edge-only", "default", 300, origin)]
    else:
        usage = [("center-only", "default", 5, origin), ("common", "default", 2, origin)]
        prices = [("center-only", "default", 500, origin), ("common", "default", 200, origin)]
    assert _bucket_rows_on_disk(merged_db) == (usage, prices)
    ((name, complete, projects, requests),) = _read(
        merged_db, "SELECT name, complete, projects, requests FROM usage_imports",
    )
    assert (name, bool(complete), requests) == (winner, edge_complete if winner == "Edge" else center_complete, 7)
    assert [project["name"] for project in json.loads(projects).values()] == [f"{winner} project"]
    if not complete:
        listed = subprocess.run([sys.executable, "-m", "aiteam", "usage", "imports", "--db", str(merged_db)],
                                capture_output=True, text=True, timeout=15, check=False)
        assert listed.returncode == 0, listed.stderr
        assert "没导完，重新导入同一个文件即可" in listed.stdout


def test_merge_assigns_unique_names_so_the_cli_removes_only_the_selected_import(snapshot_db, tmp_path):
    edge, center = _fork(snapshot_db, tmp_path)
    edge_computer, reserved, center_computer = "d" * 64, "e" * 64, "a" * 64
    for db, computer, name in ((edge, edge_computer, "Desk"), (edge, reserved, "Desk (2)"),
                               (center, center_computer, "desk")):
        _put(db, _import_record(computer, name, at(10, 30), 1), *_bucket_rows(computer, 1, f"import:{computer}"))

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    assert dict(_read(merged_db, "SELECT computer_id, name FROM usage_imports")) == {
        edge_computer: "Desk", reserved: "Desk (2)", center_computer: "desk (3)",
    }
    removed = subprocess.run([sys.executable, "-m", "aiteam", "usage", "imports", "--db", str(merged_db),
                              "--remove", "dEsK (3)", "--json"], capture_output=True, text=True, timeout=15, check=True)
    assert json.loads(removed.stdout)["computer_id"] == center_computer
    for table in ("usage_time_buckets", "pricing_usage_buckets"):
        assert _read(merged_db, f"SELECT source_id FROM {table} ORDER BY source_id") == [(edge_computer,), (reserved,)]


def test_measured_claude_session_replaces_the_import_with_its_portable_identity(snapshot_db, tmp_path):
    edge, center = _fork(snapshot_db, tmp_path)
    computer = "a" * 64
    imported = _bucket_rows("claude-code:shared-session", 2, f"import:{computer}", "fast",
                            priced=False, harness="claude-code")
    _put(edge, _import_record(computer, "Portable computer", at(10, 30), 2), *imported)
    agent = AgentModel(id="measured-agent", session_id="shared-session", team_id="team-air", name="Agent",
                       role="leader", status="busy", created_at=at(8), last_active_at=at(10), harness="claude-code")
    _put(center, agent, *_bucket_rows("measured-agent", 5, "", priced=False, harness="claude-code"))

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    assert _bucket_rows_on_disk(merged_db) == ([("measured-agent", "default", 5, CENTER_NODE)], [])
    assert _read(merged_db, "SELECT requests, first_bucket, last_bucket FROM usage_imports") == [(0, None, None)]


@pytest.mark.parametrize("has_agent", [False, True], ids=["stored-alias", "agent-wins"])
def test_merge_matches_native_claude_usage_with_an_import_after_an_agent_collision(snapshot_db, tmp_path, has_agent):
    edge, center = _fork(snapshot_db, tmp_path)
    computer, source, origin = "a" * 64, "foreign-agent", "synced-node"
    portable = "claude-code:shared-transcript"
    _put(edge, _import_record(computer, "Imported computer", at(10, 30), 2),
         *_bucket_rows(portable, 2, f"import:{computer}", "fast", priced=False, harness="claude-code"),
         UsageSourceAliasModel(upload_node="another-node", source_id=source, portable_source="claude-code:another"))
    fallback = "claude-code:outdated" if has_agent else portable
    _put(center, UsageSourceAliasModel(upload_node=origin, source_id=source, portable_source=fallback),
         *_bucket_rows(source, 5, origin, priced=False, harness="claude-code"))
    if has_agent:
        _put(center, AgentModel(id=source, session_id="shared-transcript", team_id="team-air", name="Agent",
                                role="leader", status="busy", created_at=at(8), last_active_at=at(10),
                                harness="claude-code", origin_node=origin))

    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == 0
    merged_db = tmp_path / "out" / "preview" / "merged.db"
    assert _bucket_rows_on_disk(merged_db) == ([(source, "default", 5, CENTER_NODE)], [])
    assert _read(merged_db, "SELECT upload_node, source_id, portable_source FROM usage_source_aliases ORDER BY 1") == [
        ("another-node", source, "claude-code:another"), (origin, source, fallback),
    ]


def test_deletions_stay_unless_the_other_side_changed_the_row(merged) -> None:
    db, report = merged
    memories = dict(_read(db, "SELECT id, invalid_at FROM memories"))
    assert "mem-gone" not in memories and "report-gone" not in {r[0] for r in _read(db, "SELECT id FROM reports")}
    assert memories["mem-revived"] == "2026-11-15 10:50:00.000000"  # deleted on the edge, invalidated on the center
    decisions = {(d["table"], d["pk"]): (d["honoured"], d["rule"]) for d in report["deletions"]}
    assert decisions[("memories", "mem-gone")] == (True, "deleted")
    assert decisions[("memories", "mem-revived")] == (False, "delete_vs_update")


def test_derived_and_process_state_is_emptied_and_local_rows_are_joined(merged) -> None:
    db, _ = merged
    assert _read(db, "SELECT count(*) FROM account_plan_summaries") == [(0,)]
    assert _read(db, "SELECT count(*) FROM governance_lease") == [(0,)]
    cursors = {r[0] for r in _read(db, "SELECT source_id FROM codex_usage_source_cursors")}
    assert cursors == {"cursor-air", "cursor-mini"}
    assert _read(db, "SELECT count(*) FROM sync_changes") == [(0,)]
    assert _read(db, "SELECT capture, registered_node FROM sync_state") == [(0, "")]
    assert _read(db, "PRAGMA quick_check") == [("ok",)]


def test_a_text_compressed_on_one_side_only_is_the_same_text(snapshot_db: Path, tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    command, output = "git log --oneline " * 20, "nothing to commit " * 20
    for db in (edge, center):
        _put(db, *[AgentActivityModel(id=name, agent_id="agent-air", session_id="s-a", tool_name="Bash",
                                      timestamp=at(8, 30), status="running", input_summary=command)
                   for name in ("act-same", "act-ended")])
    _sql(edge, "UPDATE agent_activities SET status = 'completed', output_summary = ? WHERE id = 'act-ended'",
         (output,))
    assert compress_rows(edge) == 3
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == 0

    report = json.loads((out / "preview" / "merged.report.json").read_text(encoding="utf-8"))
    differing = {(c["pk"], c["field"]): c for c in report["conflicts"] if c["table"] == "agent_activities"}
    assert set(differing) == {("act-ended", "status"), ("act-ended", "output_summary")}
    values = differing["act-ended", "output_summary"]
    assert {values["winner_value"], values["loser_value"]} == {output, ""}
    rows = _read(out / "preview" / "merged.db", "SELECT input_summary FROM agent_activities WHERE id LIKE 'act-%'")
    assert [decode(stored) for stored, in rows] == [command] * 2


def test_a_different_clock_convention_or_schema_stops_the_merge(snapshot_db: Path, tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    _sql(center, "PRAGMA user_version = 1")
    assert _run(edge, center, tmp_path / "a", "--center-node", CENTER_NODE) == mf.EXIT_MISMATCH
    assert not (tmp_path / "a" / "preview" / "merged.db").exists()
    edge, center = _fork(snapshot_db, tmp_path)
    _sql(center, "ALTER TABLE tasks ADD COLUMN extra TEXT")
    assert _run(edge, center, tmp_path / "b", "--center-node", CENTER_NODE) == mf.EXIT_MISMATCH
    aborted = json.loads((tmp_path / "b" / "preview" / "aborted.report.json").read_text(encoding="utf-8"))
    assert aborted["abort"]["details"][0]["object"] == "table tasks"


def test_column_order_and_create_text_do_not_count_as_schema(tmp_path: Path) -> None:
    con = sqlite3.connect(":memory:")
    con.execute(f"ATTACH '{tmp_path / 'x.db'}' AS e")
    con.execute(f"ATTACH '{tmp_path / 'y.db'}' AS c")
    con.execute("CREATE TABLE e.t (a VARCHAR(5), b INTEGER)")
    con.execute("CREATE TABLE c.t (b INT NOT NULL DEFAULT 0)")
    con.execute("ALTER TABLE c.t ADD COLUMN a TEXT")
    assert mf.schema_signature(con, "e") == mf.schema_signature(con, "c")
    con.execute("ALTER TABLE c.t ADD COLUMN z REAL")
    assert mf.schema_signature(con, "e") != mf.schema_signature(con, "c")


def test_a_column_declared_boolean_then_integer_is_one_schema(tmp_path: Path) -> None:
    """sync_state.capture: Boolean (NUMERIC) on a database upgraded through phase 0, Integer
    on one created later; both hold the same integers. A real type change still stops it."""
    con = sqlite3.connect(":memory:")
    con.execute(f"ATTACH '{tmp_path / 'x.db'}' AS e")
    con.execute(f"ATTACH '{tmp_path / 'y.db'}' AS c")
    con.execute("CREATE TABLE e.t (capture BOOLEAN NOT NULL)")
    con.execute("CREATE TABLE c.t (capture INTEGER NOT NULL)")
    assert mf.schema_signature(con, "e") == mf.schema_signature(con, "c")
    con.execute("CREATE TABLE e.u (v TEXT)")
    con.execute("CREATE TABLE c.u (v INTEGER)")
    assert mf.schema_signature(con, "e") != mf.schema_signature(con, "c")


def test_a_database_that_already_syncs_is_refused(snapshot_db: Path, tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    _sql(center, "UPDATE sync_state SET registered_node = 'mini-0000'")
    assert _run(edge, center, tmp_path / "out", "--center-node", CENTER_NODE) == mf.EXIT_SYNCED


def test_one_unique_value_held_by_two_new_rows_stops_the_merge(snapshot_db: Path, tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    _put(edge, TeamModel(id="team-x-air", name="session-dddd", created_at=at(10), updated_at=at(10)))
    _put(center, TeamModel(id="team-x-mini", name="session-dddd", created_at=at(10), updated_at=at(10)))
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == mf.EXIT_COLLISION
    aborted = json.loads((out / "preview" / "aborted.report.json").read_text(encoding="utf-8"))
    assert aborted["collisions"] == [{"table": "teams", "columns": ["name"], "value": ["session-dddd"],
                                      "center_row": "team-x-mini", "edge_row": "team-x-air"}]
    assert not (out / "preview" / "merged.db").exists()


def test_apply_archives_read_only_and_a_second_run_finds_the_result(snapshot_db: Path, tmp_path: Path,
                                                                    capsys) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    _diverge(edge, center)
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE, "--apply") == mf.EXIT_USAGE  # needs node.json
    node = _node_file(tmp_path / "node.json")
    assert _run(edge, center, out, "--center-node-file", str(node), "--apply") == 0
    manifest = json.loads((out / "archive" / "MANIFEST.json").read_text(encoding="utf-8"))
    for entry, source in zip(manifest["files"], (edge, center), strict=True):
        archived = out / "archive" / entry["archive"]
        assert entry["sha256"] == _sha(archived) == _sha(source)
        assert not archived.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    (merged,) = out.glob("merged-*.db")
    assert _read(merged, "SELECT origin_node FROM tasks WHERE id = 't-mini-new'") == [(CENTER_NODE,)]
    stamp = merged.stat().st_mtime_ns
    capsys.readouterr()
    assert _run(edge, center, out, "--center-node-file", str(node), "--apply") == 0
    assert "已合并过" in capsys.readouterr().out and merged.stat().st_mtime_ns == stamp
    assert not list(out.glob(".work-*"))


def test_a_run_that_dies_leaves_no_result_and_the_next_one_cleans_up(snapshot_db: Path, tmp_path: Path,
                                                                     monkeypatch) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    out = tmp_path / "out"

    def die(self) -> None:
        raise RuntimeError("killed")

    with monkeypatch.context() as patch:
        patch.setattr(mf.Merger, "_reset_sync_bookkeeping", die)
        with pytest.raises(RuntimeError):
            _run(edge, center, out, "--center-node", CENTER_NODE)
    assert not (out / "preview").exists() and not list(out.glob(".work-*"))
    (out / ".work-99999").mkdir()  # what a hard kill leaves behind
    (out / ".work-99999" / "merged.db").write_bytes(b"half")
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == 0
    assert not list(out.glob(".work-*")) and (out / "preview" / "merged.db").exists()


def test_fields_that_only_advance_join_and_the_first_invalidation_stays(merged) -> None:
    db, report = merged
    assert _read(db, "SELECT accessed_at FROM memories WHERE id = 'mem-keep'") == [("2026-11-15 11:00:00.000000",)]
    assert _read(db, "SELECT invalid_at, invalidated_by FROM memories WHERE id = 'mem-twice'") == [
        ("2026-11-15 10:05:00.000000", "by-mini")]
    participants, status = _read(db, "SELECT participants, status FROM meetings WHERE id = 'meet'")[0]
    assert (json.loads(participants), status) == (["a", "air", "mini"], "concluded")
    rules = {(c["table"], c["pk"], c["field"]): c["rule"] for c in report["conflicts"]}
    assert rules[("memories", "mem-twice", "invalid_at")] == "invalidated_first"
    assert ("memories", "mem-keep", "accessed_at") not in rules and ("meetings", "meet", "participants") not in rules


def test_a_project_deletion_takes_its_rows_unless_the_other_side_kept_using_it(snapshot_db: Path,
                                                                                tmp_path: Path) -> None:
    edge, center = _fork(snapshot_db, tmp_path)
    for project in (GONE, KEPT):  # the center deleted both projects with their rows
        for table, column in (("tasks", "project_id"), ("reports", "project_id"), ("projects", "id")):
            _sql(center, f"DELETE FROM {table} WHERE {column} = ?", (project,))
    _put(edge, _task("task-new-in-kept", project=KEPT, created_at=at(10)))  # the edge kept working in one
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == 0
    db = out / "preview" / "merged.db"
    assert _read(db, "SELECT id FROM projects WHERE id IN (?, ?)", (GONE, KEPT)) == [(KEPT,)]
    assert {r[0] for r in _read(db, "SELECT id FROM tasks WHERE project_id IN (?, ?)", (GONE, KEPT))} == {
        "task-2", "task-new-in-kept"}
    assert _read(db, "SELECT id FROM reports WHERE project_id IN (?, ?)", (GONE, KEPT)) == [("report-2",)]
    report = json.loads((out / "preview" / "merged.report.json").read_text(encoding="utf-8"))
    rules = {(d["table"], d["pk"]): d["rule"] for d in report["deletions"]}
    assert rules[("projects", GONE)] == "deleted" and rules[("tasks", "task-1")] == "project_deleted"
    assert rules[("projects", KEPT)] == "delete_vs_update" and rules[("reports", "report-2")] == "project_kept"


def test_the_rule_tables_name_real_tables_and_columns() -> None:
    from aiteam.storage.models import Base

    columns = {name: set(table.columns.keys()) for name, table in Base.metadata.tables.items()}
    assert mf.DELETABLE <= SHARED_TABLES and set(mf.CLEARED) <= set(LOCAL_TABLES)
    assert set(mf.STATUS_GROUPS) <= set(STATUS_RANKS)
    assert all(mf.BORN[table] in columns[table] for table in mf.DELETABLE)
    assert all("project_id" in columns[t] and "created_at" in columns[t] for t in mf.PROJECT_CHILDREN)
    for rules in (mf.WATERMARKS, mf.STATUS_GROUPS, mf.UNION_LISTS):
        assert all(set(fields) <= columns[table] for table, fields in rules.items())
    assert all(set(mf._INVALIDATION) <= columns[table] for table in mf.INVALIDATION_TABLES)


def test_a_second_run_on_the_same_output_waits_its_turn(snapshot_db: Path, tmp_path: Path) -> None:
    import fcntl

    edge, center = _fork(snapshot_db, tmp_path)
    out = tmp_path / "out"
    assert _run(edge, center, out, "--center-node", CENTER_NODE) == 0
    with (out / ".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _run(edge, center, out, "--center-node", CENTER_NODE) == mf.EXIT_USAGE
    # The running one's files are left alone.
    assert (out / "preview" / "merged.db").exists() and not (out / "preview" / "aborted.report.json").exists()


def test_the_application_reads_the_merged_database(merged) -> None:
    db, _ = merged

    async def read() -> tuple:
        repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{db}")
        await repo.init_db()  # a later start migrates nothing and keeps every row
        try:
            return await repo.get_task("t-conflict"), await repo.list_task_memos("t-done")
        finally:
            await close_db()

    task, memos = asyncio.run(read())
    assert (task.status, task.title, task.config["task_management"]["revision"]) == ("completed", "mini 标题", 6)
    assert [memo.memo_type for memo in memos] == ["issue"] and memos[0].meta == {}
