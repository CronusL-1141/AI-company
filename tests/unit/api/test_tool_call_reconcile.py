"""Tool calls no hook event brought, filled in from Claude Code transcripts.

Through the hook entry (HookTranslator.handle_event) and a service start, on a database file;
what is asserted is read back from that file. tests/unit/api/test_tool_call_reconcile_kill.py
does the same with a service process that is killed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from aiteam.api import tool_call_reconcile
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.clock import parse_utc, utc_now
from aiteam.ids import cc_tool_activity_id
from aiteam.storage import transcript_tool_calls as storage
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.tool_call_events import TOOL_CALL_EVENT_TYPES, list_tool_call_events
from tests.cc_transcripts import Call, Transcript

SESSION = "11111111-2222-4333-8444-555555555555"
ANOTHER = "99999999-2222-4333-8444-555555555555"
FROM_TRANSCRIPT = {"recorded_from": "transcript"}
# What a row says of its call, whoever wrote it.
FACTS = ("agent_id", "session_id", "tool_name", "input_summary", "output_summary", "status", "error",
         "turn_id", "ended_at", "origin_node")


class World:
    """A registered project, Claude Code's transcripts of it, and the service over one database file."""

    def __init__(self, folder: Path, database: Path, url: str) -> None:
        self.root = folder / "project"
        self.root.mkdir()
        self.projects = folder / "config" / "projects"
        self.database = database
        self.repo = StorageRepository(db_url=url)
        self.restart()

    def restart(self) -> None:
        """A service process with nothing in memory."""
        self.translator = HookTranslator(repo=self.repo, event_bus=EventBus(repo=self.repo))

    async def start(self) -> None:
        """What a service start does about transcripts (deps.init_dependencies)."""
        self.restart()
        await self.translator.start_tool_call_reconcile()
        await self.translator.drain()

    async def post(self, payload: dict) -> dict:
        result = await self.translator.handle_event(payload)
        await self.translator.drain()
        return result

    def session(self, session_id: str = SESSION, **more) -> Transcript:
        return Transcript.main(self.projects, session_id, **{"cwd": str(self.root), **more})

    def rows(self) -> dict[str, dict]:
        """Every activity row, by id."""
        return {row["id"]: row for row in self.query("SELECT * FROM agent_activities")}

    def row(self, call: Call, session_id: str = SESSION) -> dict:
        return self.rows()[cc_tool_activity_id(session_id, call.id)]

    def query(self, sql: str) -> list[dict]:
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql)]

    def agents(self) -> dict[str, dict]:
        return {row["name"]: row for row in self.query("SELECT * FROM agents")}


@pytest_asyncio.fixture()
async def world(tmp_path, migrated_db, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    database = tmp_path / "aiteam.db"
    world = World(tmp_path, database, migrated_db(database))
    await world.repo.create_project("project", root_path=str(world.root))
    await world.start()  # from here on, tool calls are taken from transcripts
    yield world
    await world.translator.drain()
    await close_db()


CALLS = [
    Call("toolu_bash"),
    Call("toolu_read", "Read", {"file_path": "/w/a.py"}, {"type": "text", "file": {"numLines": 3}}),
    Call("toolu_edit", "Edit", {"file_path": "/w/b.py", "old_string": "x", "new_string": "y"}, {"filePath": "/w/b.py"}),
    Call("toolu_text", "mcp__x__y", {"q": 1}, "plain answer"),
    Call("toolu_list", "mcp__x__z", {}, [{"type": "text", "text": "blocks"}]),
    Call("toolu_long", input={"command": "x" * 9000}, response={"stdout": "é\x1b[31m \n" * 900}),
    Call("toolu_fails", input={"command": "false"}, text="Exit code 1\nboom", failed=True),
]


async def test_a_call_no_event_brought_reads_as_if_its_events_had(world):
    live, missed = world.session(ANOTHER), world.session()
    for call in CALLS:
        live.start(call)
        await world.post(live.live("PreToolUse", call))
        live.end(call)
        await world.post(live.live("PostToolUseFailure" if call.failed else "PostToolUse", call))
        missed.run(call)
    await world.post(missed.live("Stop"))

    rows, leaders = world.rows(), {row["session_id"]: row for row in world.query("SELECT * FROM agents")}
    assert len(rows) == 2 * len(CALLS)
    for call in CALLS:
        shown, filled = (rows[cc_tool_activity_id(session, call.id)] for session in (ANOTHER, SESSION))
        theirs = {"agent_id": leaders[SESSION]["id"], "session_id": SESSION}
        assert {name: filled[name] for name in FACTS} == {name: shown[name] for name in FACTS} | theirs, call.id
        assert json.loads(shown["tool_events"]) == {"start": {}, "end": {}}
        assert json.loads(filled["tool_events"]) == {"start": FROM_TRANSCRIPT, "end": FROM_TRANSCRIPT}
        assert filled["duration_ms"] == 250  # from its line in the transcript to its result's


async def test_filled_in_calls_are_listed_among_the_events_and_say_where_they_come_from(world):
    session = world.session()
    session.run(CALLS[0])
    session.run(CALLS[-1])
    await world.post(session.live("Stop"))
    events = await list_tool_call_events(world.repo.db_url, types=TOOL_CALL_EVENT_TYPES, limit=10)
    assert [event.type for event in events] == ["cc.tool_failed", "cc.tool_use", "cc.tool_complete", "cc.tool_use"]
    assert {event.data["recorded_from"] for event in events} == {"transcript"}


async def test_a_running_row_is_closed_and_a_finished_one_left_alone(world):
    session = world.session()
    seen, half = Call("toolu_seen", response={"stdout": "as posted"}), Call("toolu_half")
    await world.post(session.live("PreToolUse", seen))
    await world.post(session.live("PostToolUse", seen))
    await world.post(session.live("PreToolUse", half))
    before = world.row(seen)
    opened = world.row(half)
    for call in (seen, half):
        session.start(call)
        ended = session.end(call, toolUseResult={"stdout": "as written"})
    await world.post(session.live("Stop"))

    assert world.row(seen) == before
    closed = world.row(half)
    assert (closed["status"], closed["output_summary"]) == ("completed", "as written")
    assert closed["timestamp"] == opened["timestamp"]  # a value that is there stays
    assert timedelta() <= ended - parse_utc(closed["timestamp"]) - timedelta(milliseconds=closed["duration_ms"]) < \
        timedelta(milliseconds=1)
    assert json.loads(closed["tool_events"]) == {"start": {}, "end": FROM_TRANSCRIPT}


async def test_a_call_in_progress_stays_open_until_its_result_is_there(world):
    session, call = world.session(), Call("toolu_1")
    done = session.run(Call("toolu_0"))
    session.start(call)
    await world.post(session.live("Stop"))
    assert (world.row(done)["status"], world.row(call)["status"]) == ("completed", "running")
    assert world.row(call)["duration_ms"] is None
    session.line("user", {"content": "a prompt meanwhile"})
    await world.post(session.live("Stop"))
    assert world.row(call)["status"] == "running"
    session.end(call)
    await world.post(session.live("Stop"))
    assert world.row(call)["status"] == "completed" and len(world.rows()) == 2


LATE = {"start then end": ("PreToolUse", "PostToolUse"), "end then start": ("PostToolUse", "PreToolUse")}


@pytest.mark.parametrize("order", LATE.values(), ids=LATE)
@pytest.mark.parametrize("in_progress", [True, False], ids=["read before the result", "read after the result"])
async def test_an_event_that_comes_after_the_transcript_was_read_adds_no_row(world, order, in_progress):
    session, call = world.session(), Call("toolu_1", response={"stdout": "as posted"})
    session.start(call)
    if not in_progress:
        session.end(call, toolUseResult={"stdout": "as written"})
    await world.post(session.live("Stop"))
    for event in order:
        await world.post(session.live(event, call))
    if in_progress:
        session.end(call, toolUseResult={"stdout": "as written"})
    await world.post(session.live("Stop"))
    (row,) = world.rows().values()
    assert row["status"] == "completed"
    # Whichever recorded the end first is kept: the event where the result was not read yet.
    assert row["output_summary"] == ("as posted" if in_progress else "as written")


@pytest.mark.parametrize("order", LATE.values(), ids=LATE)
async def test_what_the_events_said_is_kept_when_the_transcript_is_read_later(world, order):
    session, call = world.session(), Call("toolu_1", response={"stdout": "as posted"})
    for event in order:
        await world.post(session.live(event, call) | {"duration_ms": 40})
    before = world.row(call)
    session.start(call)
    session.end(call, toolUseResult={"stdout": "as written"})
    await world.post(session.live("Stop"))
    assert world.rows() == {before["id"]: before} and before["output_summary"] == "as posted"


async def test_events_and_transcript_racing_for_the_same_calls_leave_one_row_each(world):
    session = world.session()
    calls = [Call(f"toolu_{n}", response={"stdout": f"answer {n}"}) for n in range(40)]
    session.start(*calls[:20])
    await world.post(session.live("PreToolUse", calls[0]))
    order = random.Random(7)

    async def events(call: Call) -> None:
        for event in order.sample(["PreToolUse", "PostToolUse"], 2):
            await asyncio.sleep(order.random() / 50)
            await world.translator.handle_event(session.live(event, call))

    async def transcript() -> None:
        for n in range(len(calls)):
            if n >= 20:
                session.start(calls[n])
            session.end(calls[n])
            await world.translator.handle_event(session.live("Stop"))

    await asyncio.gather(transcript(), *map(events, calls))
    await world.post(session.live("Stop"))
    rows = world.rows()
    assert set(rows) == {cc_tool_activity_id(SESSION, call.id) for call in calls}
    assert {(row["status"], row["output_summary"]) for row in rows.values()} == {
        ("completed", f"answer {n}") for n in range(40)}


async def test_a_subagents_calls_are_its_own(world):
    session = world.session()
    session.run(Call("toolu_launch", "Agent"))
    agent = session.subagent("a0b1c2d3", "builder")
    await world.post(agent.live("SubagentStart"))
    call = agent.run(Call("toolu_1"))
    await world.post(agent.live("SubagentStop"))
    row, builder = world.row(call), world.agents()["builder"]
    assert (row["agent_id"], row["session_id"]) == (builder["id"], SESSION)
    assert json.loads(row["tool_events"])["end"] == {"agent_name": "builder", **FROM_TRANSCRIPT}


async def test_a_subagent_whose_events_were_all_lost_is_registered_as_they_would_have(world):
    session = world.session()
    session.run(Call("toolu_launch", "Agent"))
    agent, member = (session.subagent("a0b1c2d3", "builder"),
                     session.subagent("e4f5a6b7", "workflow-subagent", workflow="wf_1234abcd-ef0"))
    mine, theirs = agent.run(Call("toolu_1")), member.run(Call("toolu_2"))
    await world.post(session.live("SessionEnd"))

    agents = world.agents()
    leader, builder, fanned_out = agents["Leader"], agents["builder"], agents["wf-e4f5a6b7"]
    assert world.row(mine)["agent_id"] == builder["id"] and world.row(theirs)["agent_id"] == fanned_out["id"]
    assert builder["cc_tool_use_id"] == "a0b1c2d3" and builder["session_id"] == SESSION
    assert {row["project_id"] for row in agents.values()} == {leader["project_id"]} != {None}
    # Registered by what it did, not as if it worked now.
    assert builder["status"] == "waiting" and parse_utc(builder["last_active_at"]) == agent.now - agent.tick
    teams = {row["id"]: row["name"] for row in world.query("SELECT * FROM teams")}
    assert teams[builder["team_id"]] == teams[leader["team_id"]] and teams[fanned_out["team_id"]] == \
        "workflow-wf_1234abcd-ef0"


async def test_a_stop_reads_the_subagents_whose_own_stop_was_lost(world):
    session = world.session()
    agent = session.subagent("a0b1c2d3", "builder")
    await world.post(agent.live("SubagentStart"))
    call = agent.run(Call("toolu_1"))
    session.run(Call("toolu_0"))
    await world.post(session.live("Stop"))
    assert world.row(call)["status"] == "completed"


async def test_a_session_outside_every_project_gets_no_rows(world, tmp_path):
    stray = world.session(cwd=str(tmp_path / "elsewhere"))
    stray.run(Call("toolu_1"))
    stray.subagent("a0b1c2d3", "builder").run(Call("toolu_2"))
    await world.start()
    assert world.rows() == {} and world.agents() == {}


async def test_a_start_fills_in_what_was_missed_while_no_service_ran(world):
    known, new = world.session(), world.session(ANOTHER)
    before = known.run(Call("toolu_before"))
    await world.post(known.live("Stop"))
    missed = [known.run(Call("toolu_down")), new.run(Call("toolu_new"))]
    sub = new.subagent("a0b1c2d3", "builder").run(Call("toolu_sub"))
    await world.start()
    first = world.rows()
    assert set(first) == {cc_tool_activity_id(SESSION, before.id), cc_tool_activity_id(SESSION, missed[0].id),
                          cc_tool_activity_id(ANOTHER, missed[1].id), cc_tool_activity_id(ANOTHER, sub.id)}
    assert {row["status"] for row in first.values()} == {"completed"}
    await world.start()
    assert world.rows() == first


async def test_history_is_left_as_it_was_recorded(world):
    """What was written before this database took calls from transcripts is passed over: a
    session that began earlier is taken from there on, and one long over is not opened."""
    earlier = utc_now() - timedelta(hours=1)
    going_on, over = world.session(now=earlier), world.session(ANOTHER, now=earlier)
    going_on.run(Call("toolu_old"))
    over.run(Call("toolu_older"))
    os.utime(over.path, (earlier.timestamp(), earlier.timestamp()))
    going_on.now = utc_now()
    call = going_on.run(Call("toolu_new"))
    await world.start()
    assert set(world.rows()) == {cc_tool_activity_id(SESSION, call.id)}
    assert [row["path"] for row in world.query("SELECT * FROM cc_transcript_positions")] == [str(going_on.path)]


async def test_the_position_of_a_transcript_that_is_gone_goes_at_the_next_start(world):
    kept, gone = world.session(), world.session(ANOTHER)
    for session in (kept, gone):
        session.run(Call("toolu_1"))
        await world.post(session.live("Stop"))
    gone.path.unlink()
    await world.start()
    assert [row["path"] for row in world.query("SELECT * FROM cc_transcript_positions")] == [str(kept.path)]
    assert len(world.rows()) == 2


async def test_lines_that_come_after_the_event_are_read_by_the_next(world):
    session, call = world.session(), Call("toolu_1")
    session.run(Call("toolu_0"))
    await world.post(session.live("Stop"))
    session.start(call)
    line = json.dumps({"type": "user", "sessionId": SESSION, "timestamp": session.now.isoformat(), "message": {
        "content": [{"type": "tool_result", "tool_use_id": call.id, "content": "ok"}]}, "toolUseResult": "ok"})
    session.write(line[:50])
    await world.post(session.live("Stop"))
    assert world.row(call)["status"] == "running"
    session.write(line[50:] + "\n")
    await world.post(session.live("Stop"))
    assert world.row(call)["output_summary"] == "ok"


async def test_a_long_read_goes_through_a_process_of_its_own_and_in_steps(world, monkeypatch):
    monkeypatch.setattr(tool_call_reconcile, "THREAD_BYTES", 2_000)
    monkeypatch.setattr(tool_call_reconcile, "CALLS_PER_READ", 7)
    session = world.session()
    calls = [session.run(Call(f"toolu_{n}", response={"stdout": f"答 {n}"})) for n in range(12)]
    await world.post(session.live("Stop"))
    assert [world.row(call)["output_summary"] for call in calls] == [f"答 {n}" for n in range(12)]
    assert len(world.rows()) == 12


async def test_a_transcript_that_cannot_be_read_does_not_keep_the_others(world, caplog, monkeypatch):
    broken, fine = world.session(), world.session(ANOTHER)
    broken.run(Call("toolu_1"))
    call = fine.run(Call("toolu_2"))
    read = tool_call_reconcile._read

    async def refuse(path, *args):
        if path == str(broken.path):
            raise PermissionError(path)
        return await read(path, *args)

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(tool_call_reconcile, "_read", refuse)
        await world.start()
    assert set(world.rows()) == {cc_tool_activity_id(ANOTHER, call.id)}
    assert str(broken.path) in caplog.text
    await world.start()
    assert len(world.rows()) == 2


async def test_a_transcript_never_written_costs_the_database_nothing(world, monkeypatch):
    """An in-memory database is one connection for all: any statement here lands in whatever is being handled."""
    opened = []
    monkeypatch.setattr(storage, "get_session", lambda url: opened.append(url))
    world.restart()
    await world.post({"hook_event_name": "Stop", "session_id": SESSION, "cwd": str(world.root),
                      "transcript_path": str(world.projects / "-p" / f"{SESSION}.jsonl")})
    assert opened == []


async def test_a_codex_session_is_left_to_its_own_reader(world, monkeypatch):
    monkeypatch.setattr(HookTranslator, "_tool_calls", None)  # any use of it fails
    await world.post({"hook_event_name": "Stop", "session_id": SESSION, "harness": "codex",
                      "transcript_path": f"/home/x/.codex/sessions/2026/12/01/rollout-{SESSION}.jsonl"})
    await world.post({"hook_event_name": "Stop", "session_id": SESSION, "cwd": str(world.root)})
