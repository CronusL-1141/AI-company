"""Machine check: every read behind the execution lanes is bounded by an index.

agent_activities has no time index; a read bounded by time alone scanned a 3.9 GB
database for 9.8 s (docs/subagent-execution-lanes-design.md §4.5). Each statement
the read model issues is captured off the engine and run through EXPLAIN QUERY PLAN:
no full scan (SCAN, with or without an index) of agent_activities, events, agents or
agent_dispatches is allowed; only SEARCH, which an indexed key bounds.
The call table must cover every reader of aiteam.storage.lane_queries, so a new
reader cannot slip in unchecked.
"""

from __future__ import annotations

import inspect
import re
import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import event

from aiteam.clock import utc_now
from aiteam.storage import lane_queries
from aiteam.storage.agent_dispatches import AgentDispatchRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository

GUARDED = ("agent_activities", "events", "agents", "agent_dispatches")
NOW = utc_now()


def _calls(url: str) -> dict:
    span = lane_queries.SessionSpan(session_id="s", agent_ids=("a", "b"), start=NOW - timedelta(hours=1),
                                    end=NOW, buckets=24)
    window = {"start": NOW - timedelta(hours=6), "end": NOW, "bucket_seconds": 300}
    return {
        "session_agents": lane_queries.session_agents(url, ["s"]),
        "agent": lane_queries.agent(url, "a"),
        "window_buckets": [lane_queries.window_buckets(url, session_id="s", **window),
                           lane_queries.window_buckets(url, agent_ids=["a", "b"], **window)],
        "lane_totals": lane_queries.lane_totals(url, ["a", "b"]),
        "latest_calls": lane_queries.latest_calls(url, ["a", "b"], NOW - timedelta(minutes=15)),
        "latest_written_files": lane_queries.latest_written_files(url, ["a", "b"]),
        "latest_steps": lane_queries.latest_steps(url, ["a", "b"]),
        "compact_times": lane_queries.compact_times(url, "s", NOW - timedelta(hours=6), NOW),
        "session_workflow_runs": lane_queries.session_workflow_runs(url, "s"),
        "workflow_runs_by_wf_id": lane_queries.workflow_runs_by_wf_id(url, ["wf_1"]),
        "task_links": lane_queries.task_links(url, ["a"]),
        "bookkeeping_calls": lane_queries.bookkeeping_calls(url, "a"),
        "finished_teams": [lane_queries.finished_teams(url, "p", limit=21, after=None, only_with_subagents=True),
                           lane_queries.finished_teams(url, "p", limit=21, after=(NOW, "t"),
                                                       only_with_subagents=False)],
        "session_activity": lane_queries.session_activity(url, [span]),
        "dispatch records": [AgentDispatchRepository(url).for_sessions(["s"]),
                             AgentDispatchRepository(url).bodies(["d"])],
    }


def _readers() -> set[str]:
    return {name for name, fn in inspect.getmembers(lane_queries, inspect.iscoroutinefunction)
            if fn.__module__ == lane_queries.__name__ and not name.startswith("_")}


def _aliases(statement: str) -> dict[str, str]:
    """Alias -> table for the guarded tables named in the statement."""
    found = {table: table for table in GUARDED}
    for table, alias in re.findall(r"\b(\w+) AS (\w+)\b", statement):
        if table in GUARDED:
            found[alias] = table
    return found


@pytest.fixture()
async def captured(tmp_path, migrated_db):
    path = tmp_path / "plans.db"
    url = migrated_db(path)
    await StorageRepository(db_url=url).init_db()
    statements: list[tuple[str, tuple]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if any(table in statement for table in GUARDED) and statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((statement, tuple(parameters or ())))

    engine = engine_pool.get_engine(url).sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        calls = _calls(url)
        covered = set(calls)
        for value in calls.values():
            for coroutine in value if isinstance(value, list) else [value]:
                await coroutine
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        await engine_pool.get_engine(url).dispose()
    return path, statements, covered


async def test_every_reader_is_checked(captured):
    _, _, covered = captured
    assert _readers() <= covered, f"readers without a plan check: {_readers() - covered}"


async def test_no_full_scan_of_a_guarded_table(captured):
    path, statements, _ = captured
    assert len(statements) >= 14
    con = sqlite3.connect(path)
    try:
        for statement, parameters in statements:
            plan = [row[3] for row in con.execute(f"EXPLAIN QUERY PLAN {statement}", parameters)]
            aliases = _aliases(statement)
            for line in plan:
                # SCAN walks the whole table, also "USING INDEX" (index order, e.g. for a
                # GROUP BY); only SEARCH is bounded by the key.
                scanned = re.match(r"SCAN (\w+)(?: AS (\w+))?", line)
                if scanned:
                    name = scanned.group(2) or scanned.group(1)
                    assert name not in aliases, f"full scan of {aliases[name]}:\n{statement}\n{plan}"
    finally:
        con.close()
