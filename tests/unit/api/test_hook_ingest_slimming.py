"""Hook ingest writes one activity row per tool call; a tool event of a session at work is one transaction.

Asserted at the user's entry points: the hook route the hosts post to, and the event
list routes the activity page and the generic event tools read, across requests and
against the database file.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event

from aiteam.api import app as app_module
from aiteam.api import debug_log, deps, middleware, session_probe
from aiteam.api import event_bus as event_bus_module
from aiteam.api import hook_translator as hook_translator_module
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.routes import hooks
from aiteam.api.ws.manager import ConnectionManager
from aiteam.storage import engine_pool, table_writes
from aiteam.storage.connection import get_engine, in_unit_of_work
from aiteam.storage.repository import StorageRepository

SESSION = "11111111-2222-4333-8444-555555555555"
TOOL_EVENTS = ("cc.tool_use", "cc.tool_complete", "cc.tool_failed")
_INSERT = re.compile(r"\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+[\"`\[]?(\w+)", re.IGNORECASE)


class _Env:
    def __init__(self, database, database_url, cwd, monkeypatch) -> None:
        self.database = database
        self.database_url = database_url
        self.cwd = cwd
        self.monkeypatch = monkeypatch

    async def client(self) -> httpx.AsyncClient:
        app = app_module.create_app()
        repo = StorageRepository(db_url=self.database_url)
        await repo.init_db()
        bus = EventBus(repo=repo)
        translator = HookTranslator(repo=repo, event_bus=bus)
        app.dependency_overrides.update({
            deps.get_repository: lambda: repo,
            deps.get_event_bus: lambda: bus,
            deps.get_hook_translator: lambda: translator,
        })
        self.monkeypatch.setattr(deps, "_repository", repo)
        self.monkeypatch.setattr(deps, "_event_bus", bus)
        self.monkeypatch.setattr(deps, "_hook_translator", translator)
        self.repo, self.translator = repo, translator
        if not await repo.list_projects():
            self.project = await repo.create_project(name="ingest", root_path=str(self.cwd))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")

    def rows(self, sql: str, *params) -> list[tuple]:
        con = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def payload(self, event_name: str, tool_use_id: str | None, marker: str, **extra) -> dict:
        payload = {
            "hook_event_name": event_name, "session_id": SESSION, "cwd": str(self.cwd),
            "tool_name": "Bash", "tool_use_id": tool_use_id,
            "tool_input": {"command": f"echo {marker}", "description": marker}, **extra,
        }
        return {key: value for key, value in payload.items() if value is not None}

    async def tool_call(self, client, tool_use_id: str | None, marker: str, *, error: str | None = None,
                        is_interrupt: bool | None = None, stdout: str | None = None, **extra) -> None:
        pre = await client.post("/api/hooks/event", json=self.payload("PreToolUse", tool_use_id, marker, **extra))
        assert pre.status_code == 200, pre.text
        if error is None:
            post = self.payload("PostToolUse", tool_use_id, marker,
                                tool_response={"stdout": f"done {marker}" if stdout is None else stdout}, **extra)
        else:
            post = self.payload("PostToolUseFailure", tool_use_id, marker, error=error, is_interrupt=is_interrupt,
                                **extra)
        done = await client.post("/api/hooks/event", json=post)
        assert done.status_code == 200, done.text


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_ENABLED", "0")
    monkeypatch.setattr(debug_log, "setup_debug_log", lambda: None)
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    monkeypatch.setattr(event_bus_module, "ws_manager", ConnectionManager())
    monkeypatch.setattr(event_bus_module.cfg, "SLACK_WEBHOOK_URL", "")
    monkeypatch.delenv(hooks.HOOK_RAW_DUMP_ENV, raising=False)
    database = tmp_path / "ingest.sqlite"
    database_url = f"sqlite+aiosqlite:///{database}"
    cwd = tmp_path / "project"
    cwd.mkdir()
    try:
        yield _Env(database, database_url, cwd, monkeypatch)
    finally:
        await get_engine(database_url).dispose()


async def test_a_tool_call_is_one_activity_row_and_no_event_row(env):
    # Given a Claude Code session working in a registered project
    async with await env.client() as client:
        # When one tool call is posted, start and completion
        await env.tool_call(client, "toolu_one_row", "mk-one-row")
    # Then the database holds the call once, in the activity table, and no tool event
    assert env.rows("SELECT status, tool_name FROM agent_activities WHERE input_summary LIKE '%mk-one-row%'") == [
        ("completed", "Bash")]
    assert env.rows(
        f"SELECT COUNT(*) FROM events WHERE type IN {TOOL_EVENTS}") == [(0,)]


async def test_the_activity_page_lists_tool_calls_from_the_activity_table(env):
    # Given a session that made one call that finished and one that failed
    async with await env.client() as client:
        await env.tool_call(client, "toolu_listed_ok", "mk-listed-ok")
        await env.tool_call(client, "toolu_listed_bad", "mk-listed-bad", error="exit 1")
    # When the activity page reads its list, in a later request after a restart
    async with await env.client() as client:
        page = (await client.get("/api/events", params={"tool_calls": "true", "limit": 50})).json()["data"]
        in_project = (await client.get("/api/events", params={
            "tool_calls": "true", "project_id": env.project.id, "limit": 50})).json()["data"]
        failed_only = (await client.get("/api/events", params={
            "tool_calls": "true", "type": "cc.tool_failed"})).json()["data"]
        generic = (await client.get("/api/events", params={"limit": 200})).json()["data"]
    # Then each call shows as before: a start, and a completion or a failure
    shown = [(e["type"], e["data"]["tool_name"], e["source"]) for e in page if e["type"] in TOOL_EVENTS]
    assert Counter(shown) == Counter({
        ("cc.tool_use", "Bash", f"session:{SESSION}"): 2,
        ("cc.tool_complete", "Bash", f"session:{SESSION}"): 1,
        ("cc.tool_failed", "Bash", f"session:{SESSION}"): 1,
    })
    starts = {e["data"]["tool_input_summary"] for e in page if e["type"] == "cc.tool_use"}
    assert any("mk-listed-ok" in s for s in starts) and any("mk-listed-bad" in s for s in starts)
    times = [e["timestamp"] for e in page]
    assert times == sorted(times, reverse=True)
    assert Counter(e["type"] for e in in_project if e["type"] in TOOL_EVENTS) == Counter(
        e["type"] for e in page if e["type"] in TOOL_EVENTS)
    assert [(e["type"], e["data"]["error"]) for e in failed_only] == [("cc.tool_failed", "exit 1")]
    # And the generic event list carries no tool event any more
    assert not [e for e in generic if e["type"] in TOOL_EVENTS]


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SUBAGENT = "a1b2c3d4e5f6a7b8c"


def _shown(event: dict) -> dict:
    """What the activity page shows of an event, with the ids of rows made on the way and
    the test's own directory left out."""
    data = json.loads(_UUID.sub("<id>", json.dumps(event["data"], sort_keys=True)))
    if "cwd" in data:
        data["cwd"] = "<cwd>"
    return {"type": event["type"], "source": _UUID.sub("<id>", event["source"]), "data": data,
            "entity_type": event["entity_type"]}


async def _activity_page(client) -> list[dict]:
    answer = await client.get("/api/events", params={"tool_calls": "true", "limit": 200})
    assert answer.status_code == 200, answer.text
    return answer.json()["data"]


async def _warm_up(env, client) -> None:
    """A resumed session with its Leader, team and one sub-agent, each with a call made."""
    started = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "session_id": SESSION, "cwd": str(env.cwd), "source": "resume"})
    assert started.status_code == 200, started.text
    await env.tool_call(client, "toolu_warm_leader", "mk-warm-leader")
    sub = await client.post("/api/hooks/event", json={
        "hook_event_name": "SubagentStart", "session_id": SESSION, "cwd": str(env.cwd),
        "agent_id": SUBAGENT, "agent_type": "builder"})
    assert sub.status_code == 200, sub.text
    await env.tool_call(client, "toolu_warm_sub", "mk-warm-sub", agent_id=SUBAGENT, agent_type="builder")


async def _tool_call_batch(env, client) -> None:
    """Calls that finish, fail, are interrupted, come without an id, from a sub-agent, and one still running."""
    await env.tool_call(client, "toolu_batch_ok", "mk-batch-ok")
    await env.tool_call(client, "toolu_batch_sub", "mk-batch-sub", agent_id=SUBAGENT, agent_type="builder")
    await env.tool_call(client, "toolu_batch_bad", "mk-batch-bad", error="exit 2")
    await env.tool_call(client, "toolu_batch_esc", "mk-batch-esc", error="user pressed esc", is_interrupt=True)
    await env.tool_call(client, None, "mk-batch-noid")
    pre = await client.post("/api/hooks/event", json=env.payload("PreToolUse", "toolu_batch_open", "mk-batch-open"))
    assert pre.status_code == 200, pre.text


def _row(event_type: str, agent_name: str = "", **data) -> dict:
    return {"type": event_type, "source": "session:<id>", "entity_type": None,
            "data": {"agent_name": agent_name, "session_id": "<id>", "tool_name": "Bash", **data}}


# The activity page after _warm_up and _tool_call_batch as the service listed it when
# tool calls were stored as events (captured on the commit before), newest first.
LISTED_BEFORE = [
    _row("cc.tool_use", tool_input_summary="mk-batch-open"),
    _row("cc.tool_complete"),
    _row("cc.tool_use", tool_input_summary="mk-batch-noid"),
    _row("cc.tool_failed", error="interrupted: user pressed esc", interrupted=True),
    _row("cc.tool_use", tool_input_summary="mk-batch-esc"),
    _row("cc.tool_failed", error="exit 2", interrupted=False),
    _row("cc.tool_use", tool_input_summary="mk-batch-bad"),
    _row("cc.tool_complete", "builder"),
    _row("cc.tool_use", "builder", tool_input_summary="mk-batch-sub"),
    _row("cc.tool_complete"),
    _row("cc.tool_use", tool_input_summary="mk-batch-ok"),
    # _warm_up
    _row("cc.tool_complete", "builder"),
    _row("cc.tool_use", "builder", tool_input_summary="mk-warm-sub"),
    {"type": "decision.agent_created", "source": "team:<id>", "entity_type": None, "data": {
        "agent_id": "<id>", "agent_name": "builder", "alternatives": [], "outcome": "pending",
        "rationale": "auto_registered_via_hook", "role": "builder", "team_id": "<id>",
        "team_name": "session-11111111"}},
    {"type": "agent.status_changed", "source": "agent:<id>", "entity_type": None, "data": {
        "agent_id": "<id>", "name": "builder", "status": "busy", "trigger": "hook_auto_register"}},
    {"type": "agent.updated", "source": "repository", "entity_type": "agent", "data": {
        "agent_id": "<id>", "changes": ["status", "project_id", "last_active_at"]}},
    _row("cc.tool_complete"),
    _row("cc.tool_use", tool_input_summary="mk-warm-leader"),
    {"type": "cc.session_start", "source": "session:<id>", "entity_type": None, "data": {
        "cwd": "<cwd>", "leader": "Leader", "session_id": "<id>"}},
    {"type": "agent.updated", "source": "repository", "entity_type": "agent", "data": {
        "agent_id": "<id>", "changes": ["project_id", "status", "last_active_at"]}},
]


async def test_the_activity_page_lists_a_batch_of_tool_calls_as_before(env):
    # Given a resumed session with its Leader and a sub-agent at work
    async with await env.client() as client:
        await _warm_up(env, client)
        # When a batch of tool calls comes in
        await _tool_call_batch(env, client)
    # Then, read in a later request, the page lists the same rows, in the same order,
    # with the same fields as when the calls were stored as events
    async with await env.client() as client:
        page = await _activity_page(client)
    assert [_shown(e) for e in page] == LISTED_BEFORE


CODEX_THREAD = "01a24fba-1475-7cb0-b0dd-00000000c0de"


async def _codex_leader(env, *, source: str = "api") -> None:
    """A busy Codex Leader of CODEX_THREAD; ``source="hook"`` when its own hooks saw it."""
    team = await env.repo.create_team(name="codex-thread", mode="coordinate", project_id=env.project.id)
    await env.repo.create_agent(team_id=team.id, name="team-lead", role="leader", session_id=CODEX_THREAD,
                                source=source, status="busy", harness="codex", project_id=env.project.id)


async def _codex(client, env, event_name: str, call_id: str, **extra) -> None:
    payload = {"hook_event_name": event_name, "harness": "codex", "session_id": CODEX_THREAD,
               "cwd": str(env.cwd), "tool_name": "Bash", "tool_call_id": call_id, "turn_id": "turn-1",
               "tool_input": {"command": f"echo {call_id}"}, **extra}
    if event_name == "PostToolUse":
        payload["tool_response"] = {"stdout": f"done {call_id}"}
    answer = await client.post("/api/hooks/event", json=payload)
    assert answer.status_code == 200, answer.text


async def _codex_batch(env, client) -> datetime:
    """Codex calls that overlap, and one whose completion is redelivered with the time
    the host saw it end, which is before the completion of a call that started earlier.
    Returns that time."""
    await _codex(client, env, "PreToolUse", "call_a")
    await _codex(client, env, "PreToolUse", "call_b")
    await _codex(client, env, "PostToolUse", "call_a")
    await _codex(client, env, "PreToolUse", "call_c")
    await asyncio.sleep(0.01)
    seen_ending = datetime.now(UTC)
    await asyncio.sleep(0.01)
    await _codex(client, env, "PostToolUse", "call_b")
    await _codex(client, env, "PostToolUse", "call_c", _codex_completion_replay=True,
                 _codex_completion_observed_at=seen_ending.isoformat())
    return seen_ending


# The activity page after _codex_batch as the service listed it when tool calls were
# stored as events (captured on the commit before), newest first: call_b's completion,
# call_c's completion at the time the host saw it end, then the starts and call_a's end.
LISTED_BEFORE_CODEX = [
    _row("cc.tool_complete", completion_observed_at=None, tool_call_id="call_b"),
    _row("cc.tool_complete", completion_observed_at="<seen ending>", tool_call_id="call_c",
         hook_replay={"attempt": None, "origin_at": "<seen ending>", "origin_valid": True}),
    _row("cc.tool_use", tool_input_summary="echo call_c"),
    _row("cc.tool_complete", completion_observed_at=None, tool_call_id="call_a"),
    _row("cc.tool_use", tool_input_summary="echo call_b"),
    _row("cc.tool_use", tool_input_summary="echo call_a"),
    {"type": "agent.updated", "source": "repository", "entity_type": "agent", "data": {
        "agent_id": "<id>", "changes": ["last_active_at", "project_id"]}},
]


async def test_the_activity_page_lists_codex_calls_in_the_order_they_ended(env):
    # Given a Codex thread with its Leader in a registered project
    async with await env.client() as client:
        await _codex_leader(env)
        # When its calls overlap and one completion is redelivered with the time the host saw it end
        seen_ending = await _codex_batch(env, client)
    # Then, read in a later request, the page lists the same rows in the same order as
    # when the calls were stored as events, the redelivered end at the time it was seen
    async with await env.client() as client:
        page = await _activity_page(client)
    shown = json.loads(json.dumps([_shown(e) for e in page]).replace(seen_ending.isoformat(), "<seen ending>"))
    assert shown == LISTED_BEFORE_CODEX
    assert datetime.fromisoformat(page[1]["timestamp"]) == seen_ending
    # And the end is recorded as seen, with no duration made up from arrival times
    ended = env.rows("SELECT input_summary, ended_at, duration_ms FROM agent_activities ORDER BY input_summary")
    assert [(summary, at is not None, duration) for summary, at, duration in ended] == [
        ("echo call_a", True, None), ("echo call_b", True, None), ("echo call_c", True, None)]
    assert datetime.fromisoformat(ended[2][1]).replace(tzinfo=UTC) == seen_ending


async def test_a_codex_completion_whose_start_never_came_is_listed_when_it_ended(env):
    # Given a Codex thread whose call has just completed
    async with await env.client() as client:
        await _codex_leader(env)
        await _codex(client, env, "PreToolUse", "call_live")
        await _codex(client, env, "PostToolUse", "call_live")
        # When the completion of a call whose start never came is redelivered, ten minutes on
        seen = datetime.now(UTC) - timedelta(minutes=10)
        await _codex(client, env, "PostToolUse", "call_lost", _codex_completion_replay=True,
                     _codex_completion_observed_at=seen.isoformat())
    async with await env.client() as client:
        answer = await client.get("/api/events", params={"tool_calls": "true", "type": "cc.tool_complete", "limit": 1})
    # Then the newest completion listed is the one that ended last
    [newest] = answer.json()["data"]
    assert newest["data"]["tool_call_id"] == "call_live"
    # And the late one starts where it ended, with no duration made up
    [(started, ended, duration)] = env.rows(
        "SELECT timestamp, ended_at, duration_ms FROM agent_activities WHERE input_summary = 'echo call_lost'")
    assert started == ended and duration is None
    assert datetime.fromisoformat(ended).replace(tzinfo=UTC) == seen


async def test_a_call_of_no_known_agent_is_shown_live_and_not_stored(env, monkeypatch):
    pushed: list[tuple[str, dict]] = []

    async def noted(event_type, data, **_):
        pushed.append((event_type, data))

    monkeypatch.setattr(hook_translator_module, "broadcast", noted)
    # Given a session in a directory no project is registered for
    elsewhere = env.cwd.parent / "unregistered"
    elsewhere.mkdir()
    stray = {"session_id": "99999999-2222-4333-8444-555555555555", "cwd": str(elsewhere)}
    async with await env.client() as client:
        # When it makes a call that finishes and one that fails
        await env.tool_call(client, "toolu_stray_ok", "mk-stray-ok", **stray)
        await env.tool_call(client, "toolu_stray_bad", "mk-stray-bad", error="exit 1", **stray)
    # Then each start and end is shown live, as when tool events were stored
    common = {"tool_name": "Bash", "session_id": stray["session_id"], "agent_name": ""}
    assert pushed == [
        ("cc.tool_use", {**common, "tool_input_summary": "mk-stray-ok"}),
        ("cc.tool_complete", common),
        ("cc.tool_use", {**common, "tool_input_summary": "mk-stray-bad"}),
        ("cc.tool_failed", {**common, "error": "exit 1", "interrupted": False}),
    ]
    # And no row is written for them, in the activity table or the events table
    assert env.rows("SELECT COUNT(*) FROM agent_activities WHERE input_summary LIKE '%mk-stray%'") == [(0,)]
    assert env.rows(f"SELECT COUNT(*) FROM events WHERE type IN {TOOL_EVENTS}") == [(0,)]


async def test_one_cc_tool_call_commits_twice_and_inserts_three_rows(env):
    # Given a session whose Leader row and team exist (its first call made them)
    async with await env.client() as client:
        await env.tool_call(client, "toolu_warm", "mk-warm")
        await asyncio.sleep(0.05)
        commits: list[frozenset[str]] = []
        inserted: Counter[str] = Counter()
        unsubscribe = table_writes.subscribe(commits.append)

        def count_inserts(conn, cursor, statement, parameters, context, executemany):
            match = _INSERT.match(statement)
            if match and cursor.rowcount and cursor.rowcount > 0:
                inserted[match.group(1)] += cursor.rowcount

        engine = get_engine(env.database_url).sync_engine
        event.listen(engine, "after_cursor_execute", count_inserts)
        try:
            # When one more tool call comes in
            await env.tool_call(client, "toolu_measured", "mk-measured")
            for _ in range(5):
                await asyncio.sleep(0.02)
        finally:
            event.remove(engine, "after_cursor_execute", count_inserts)
            unsubscribe()
    # Then each of its hook events is one write transaction, and the call adds three rows:
    # its activity row and the receipts of its two deliveries
    measured = f"{len(commits)} commits {[sorted(tables) for tables in commits]}, inserted {dict(inserted)}"
    assert (len(commits), inserted) == (2, Counter({"agent_activities": 1, "hook_event_receipts": 2})), measured


async def test_the_hook_body_is_parsed_once_and_never_scanned(env, monkeypatch):
    scanned = []
    monkeypatch.setattr(middleware, "check_dict", lambda payload: scanned.append(payload) or {"safe": True})
    async with await env.client() as client:
        await env.tool_call(client, "toolu_unscanned", "mk-unscanned ../../etc")
    assert scanned == []
    assert env.rows("SELECT COUNT(*) FROM agent_activities WHERE input_summary LIKE '%mk-unscanned%'") == [(1,)]


async def test_stop_and_session_start_read_the_transcript_off_the_event_loop(env, monkeypatch, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("")
    loop_thread = threading.get_ident()
    readers: list[int] = []

    def model_of(path: str) -> str:
        readers.append(threading.get_ident())
        return "claude-synthetic"

    monkeypatch.setattr(session_probe, "read_session_model", model_of)
    async with await env.client() as client:
        for name in ("SessionStart", "Stop"):
            answer = await client.post("/api/hooks/event", json={
                "hook_event_name": name, "session_id": SESSION, "cwd": str(env.cwd),
                "transcript_path": str(transcript), "source": "resume"})
            assert answer.status_code == 200, answer.text
    assert len(readers) == 2 and loop_thread not in readers
    assert env.rows("SELECT model FROM agents WHERE session_id = ? AND role = 'leader'", SESSION) == [
        ("claude-synthetic",)]


async def test_session_end_reads_only_the_teams_of_its_session(env, monkeypatch):
    async with await env.client() as client:
        await env.tool_call(client, "toolu_before_end", "mk-before-end")
        other = await env.repo.create_team("someone-else", mode="coordinate", config={"owner_session_id": "other"})

        async def every_team(*args, **kwargs):
            raise AssertionError("SessionEnd read every team")

        monkeypatch.setattr(env.repo, "list_teams", every_team)
        answer = await client.post("/api/hooks/event", json={
            "hook_event_name": "SessionEnd", "session_id": SESSION, "cwd": str(env.cwd)})
    assert answer.status_code == 200, answer.text
    assert answer.json()["closed_teams"] == [f"session-{SESSION[:8]}"]
    assert env.rows("SELECT status FROM teams WHERE id = ?", other.id) == [("active",)]


@pytest.mark.parametrize("event_name", ["PreToolUse", "PostToolUse"])
async def test_tool_events_move_liveness_at_most_once_a_minute(env, event_name):
    async with await env.client() as client:
        await env.tool_call(client, "toolu_live_1", "mk-live-1")
        [(first,)] = env.rows("SELECT last_active_at FROM agents WHERE session_id = ? AND role = 'leader'", SESSION)
        await asyncio.sleep(0.01)
        answer = await client.post("/api/hooks/event", json=env.payload(event_name, "toolu_live_2", "mk-live-2"))
        assert answer.status_code == 200
    assert env.rows("SELECT last_active_at FROM agents WHERE session_id = ? AND role = 'leader'", SESSION) == [
        (first,)]


async def test_a_leader_call_past_the_minute_moves_its_liveness_once(env, monkeypatch):
    async with await env.client() as client:
        await env.tool_call(client, "toolu_due_1", "mk-due-1")
        # Given a minute gone by since the Leader's activity was last written
        for touched in (env.translator._agent_touch, env.translator._leader_touch):
            for key in touched:
                touched[key] -= hook_translator_module._TOUCH_EVERY + timedelta(seconds=1)
        writes: list[str] = []
        update = StorageRepository.update_agent

        async def noted(self, agent_id, **fields):
            if "last_active_at" in fields:
                writes.append(agent_id)
            return await update(self, agent_id, **fields)

        monkeypatch.setattr(StorageRepository, "update_agent", noted)
        # When the Leader makes one call, start and completion
        await env.tool_call(client, "toolu_due_2", "mk-due-2")
    # Then its last activity is written once, by the start
    assert len(writes) == 1


async def test_a_codex_leader_call_past_the_minute_moves_its_liveness_once(env, monkeypatch):
    async with await env.client() as client:
        await _codex_leader(env, source="hook")
        await _codex(client, env, "PreToolUse", "call_due_1")
        await _codex(client, env, "PostToolUse", "call_due_1")
        # Given a minute gone by since the Leader's activity was last written
        for touched in (env.translator._agent_touch, env.translator._leader_touch):
            for key in touched:
                touched[key] -= hook_translator_module._TOUCH_EVERY + timedelta(seconds=1)
        writes: list[str] = []
        update, touch = StorageRepository.update_agent, StorageRepository.touch_codex_active_agent

        async def noted_update(self, agent_id, **fields):
            if "last_active_at" in fields:
                writes.append(agent_id)
            return await update(self, agent_id, **fields)

        async def noted_touch(self, agent, **fields):
            written = await touch(self, agent, **fields)
            if written is not None:
                writes.append(agent.id)
            return written

        monkeypatch.setattr(StorageRepository, "update_agent", noted_update)
        monkeypatch.setattr(StorageRepository, "touch_codex_active_agent", noted_touch)
        # When the Leader makes one call, start and completion
        await _codex(client, env, "PreToolUse", "call_due_2")
        await _codex(client, env, "PostToolUse", "call_due_2")
    # Then its last activity is written once
    assert len(writes) == 1


async def test_the_page_cache_is_bounded_for_the_process_not_per_connection(env):
    engine = get_engine(env.database_url)
    budget_kib = engine_pool.PAGE_CACHE_BUDGET_KIB
    async with engine.connect() as first, engine.connect() as second:
        for connection in (first, second):
            assert (await connection.exec_driver_sql("PRAGMA cache_size")).scalar() == -budget_kib
            assert (await connection.exec_driver_sql("PRAGMA soft_heap_limit")).scalar() == budget_kib * 1024


# Calls of a session at work: (tool, input, error, stdout, handled whole).
TOOL_CALLS = [
    ("Bash", {"command": "echo whole", "description": "whole"}, None, None, True),
    ("Read", {"file_path": "/work/notes.md"}, None, None, True),
    ("Edit", {"file_path": "/work/notes.md", "old_string": "a", "new_string": "b"}, None, None, True),
    ("Bash", {"command": "false", "description": "fails"}, "exit 1", None, True),
    ("mcp__ai-team-os__channel_read", {"channel": "team:x"}, None, None, True),
    ("mcp__ai-team-os__task_memo_add", {"task_id": "t", "content": "c"}, None, None, True),
    # Launching Codex: its output file is resolved, its thread looked up in Codex's own files
    ("Bash", {"command": "codex exec --json p > /tmp/codex-run.jsonl"}, None, None, False),
    ("Bash", {"command": "codex exec --json p"}, None,
     '{"type":"thread.started","thread_id":"0199a213-81c0-7800-8aa1-bbab2a035a53"}\n', False),
]


def _from_the_database() -> bool:
    """Whether the frame waiting now was called from the database layer (its own locks)."""
    frame = sys._getframe(2)
    while frame is not None:
        if "/sqlalchemy/" in frame.f_code.co_filename or "/aiosqlite/" in frame.f_code.co_filename:
            return True
        frame = frame.f_back
    return False


async def test_a_whole_event_waits_on_nothing_but_the_database(env, monkeypatch):
    # Given a session at work, and a note of every other wait taken in a write transaction
    waits: list[str] = []

    def note(kind: str) -> None:
        if in_unit_of_work() and not _from_the_database():
            waits.append(kind)

    def noting(kind: str, wait):
        async def noted(*args, **kwargs):
            note(kind)
            return await wait(*args, **kwargs)
        return noted

    monkeypatch.setattr(asyncio.Lock, "acquire", noting("lock", asyncio.Lock.acquire))
    monkeypatch.setattr(asyncio.Semaphore, "acquire", noting("semaphore", asyncio.Semaphore.acquire))
    monkeypatch.setattr(asyncio, "to_thread", noting("thread", asyncio.to_thread))
    real_sleep = asyncio.sleep

    async def sleep(delay, *args, **kwargs):
        if delay:
            note("sleep")
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(session_probe, "read_session_model", lambda path: note("transcript") or "")
    monkeypatch.setattr(StorageRepository, "get_or_create_team",
                        noting("root registration", StorageRepository.get_or_create_team))
    async with await env.client() as client:
        await env.tool_call(client, "toolu_first", "mk-first")
        whole: list[bool] = []
        decide = env.translator.handles_whole
        monkeypatch.setattr(env.translator, "handles_whole", lambda payload: whole.append(decide(payload)) or whole[-1])
        # When the session's tool calls come in
        for index, (tool, tool_input, error, stdout, _) in enumerate(TOOL_CALLS):
            await env.tool_call(client, f"toolu_whole_{index}", f"mk-whole-{index}", error=error, stdout=stdout,
                                tool_name=tool, tool_input=tool_input)
    # Then no transaction waited on anything but the database, and each call that
    # does no more than its activity row was handled in one
    assert waits == []
    assert whole == [decision for *_, decision in TOOL_CALLS for _ in ("pre", "post")]


async def test_only_the_tool_events_of_a_session_at_work_are_handled_whole(env):
    async with await env.client() as client:
        translator = env.translator
        # A session's first event resolves its project and makes its Leader
        assert not translator.handles_whole(env.payload("PreToolUse", "toolu_new", "mk-new"))
        await env.tool_call(client, "toolu_at_work", "mk-at-work")
    for event_name in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        assert translator.handles_whole(env.payload(event_name, "toolu_next", "mk-next"))
    for event_name in ("SessionStart", "UserPromptSubmit", "Stop", "SubagentStop", "SessionEnd"):
        assert not translator.handles_whole(env.payload(event_name, None, "mk-other"))
    for tool in ("mcp__ai-team-os__channel_identity", "Workflow", "Agent", "SendMessage", "ExitPlanMode"):
        assert not translator.handles_whole(env.payload("PostToolUse", "toolu_tool", "mk-tool", tool_name=tool))
    launch = env.payload("PreToolUse", "toolu_launch", "mk-launch", tool_input={"command": "codex exec p"})
    assert not translator.handles_whole(launch)
    codex = env.payload("PostToolUse", "toolu_codex", "mk-codex", harness="codex")
    assert not translator.handles_whole(codex)


async def test_a_whole_event_that_fails_leaves_nothing_so_a_retry_is_handled(env, monkeypatch):
    async with await env.client() as client:
        await env.tool_call(client, "toolu_before", "mk-before")
        handle = env.translator.handle_event
        failures = [RuntimeError("disk I/O error")]

        async def fails_after_handling(payload):
            result = await handle(payload)
            if failures:
                raise failures.pop()
            return result

        monkeypatch.setattr(env.translator, "handle_event", fails_after_handling)
        with pytest.raises(RuntimeError):
            await client.post("/api/hooks/event", json=env.payload("PreToolUse", "toolu_failing", "mk-failing"))
        # What the failed handling wrote went with it, its receipt included
        assert env.rows("SELECT COUNT(*) FROM agent_activities WHERE input_summary LIKE '%mk-failing%'") == [(0,)]
        assert env.rows("SELECT COUNT(*) FROM hook_event_receipts WHERE tool_use_id = 'toolu_failing'") == [(0,)]
        retry = await client.post("/api/hooks/event", json=env.payload("PreToolUse", "toolu_failing", "mk-failing"))
        assert retry.status_code == 200 and "duplicate" not in retry.json()
    assert env.rows("SELECT COUNT(*) FROM agent_activities WHERE input_summary LIKE '%mk-failing%'") == [(1,)]
