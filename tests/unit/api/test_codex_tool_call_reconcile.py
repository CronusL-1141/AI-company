"""Tool calls no hook event brought, filled in from Codex session files.

Through the hook entry (HookTranslator.handle_event) and a service start, on a database file;
what is asserted is read back from that file. What both hosts share (positions, kills,
reads in steps) is in test_tool_call_reconcile.py and its neighbours.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

from aiteam.api import codex_transcripts, tool_call_reconcile
from aiteam.clock import parse_utc, utc_now
from aiteam.ids import codex_tool_activity_id
from aiteam.services import codex_rollout_calls, tool_call_records
from aiteam.storage.agent_dispatches import AgentDispatchRepository
from aiteam.storage.repository import StorageRepository
from aiteam.storage.transcript_tool_calls import TranscriptToolCallStore
from tests.cc_transcripts import Call
from tests.codex_rollouts import (
    CHILD,
    GRANDCHILD,
    OTHER_ROOT,
    ROOT,
    TURN,
    CodexCall,
    Rollout,
    command,
    function,
    image,
    mcp,
    spawn,
)
from tests.unit.api._reconcile_world import FROM_TRANSCRIPT, World, open_world

# What a row says of its call, whoever wrote it.
FACTS = ("tool_name", "input_summary", "output_summary", "status", "error", "turn_id", "duration_ms", "origin_node")


@pytest_asyncio.fixture()
async def world(tmp_path, migrated_db, monkeypatch):
    async with open_world(tmp_path, migrated_db, monkeypatch) as world:
        yield world


async def _began(world: World, **more) -> Rollout:
    """A session the user started, known to the OS from its first tool call on."""
    session = world.codex(**more).begin()
    await world.post(session.live("PreToolUse", command("exec-first")))
    session.run(command("exec-first"))
    await world.post(session.live("PostToolUse", command("exec-first")))
    return session


def _row(world: World, call: CodexCall, rollout: Rollout) -> dict | None:
    """The row of a call by the thread whose file this is."""
    who = f"WHERE cc_tool_use_id = '{rollout.thread_id}'"
    (agent,) = world.query(f"SELECT id FROM agents {who}") or [{"id": ""}]
    return world.rows().get(codex_tool_activity_id(agent["id"], rollout.session_id, call.id))


CALLS = [
    command("exec-1", output="é\x1b[31m \n" * 900), command("exec-2", "false", "boom\n", code=1), mcp("exec-3"),
    image("exec-4"), function("call_5"), spawn("call_6"),
    function("call_7", "list_agent_models", None, {}, "Available model overrides"),
]


async def test_a_call_no_event_brought_reads_as_if_its_events_had(world):
    live, missed = await _began(world, thread_id=OTHER_ROOT, session_id=OTHER_ROOT), await _began(world)
    helpers = [live.subagent(GRANDCHILD), missed.subagent(CHILD)]
    for helper in helpers:
        await world.post(helper.begin().live("SubagentStart"))
    for posting, silent in ((live, missed), helpers):
        for call in CALLS:
            await world.post(posting.live("PreToolUse", call))
            await world.post(posting.live("PostToolUse", call))
            silent.run(call)
            ended = silent.now - silent.tick
            assert _row(world, call, silent) is None
        await world.post(silent.live("SubagentStop" if silent.agent else "Stop"))
        for call in CALLS:
            shown, filled = _row(world, call, posting), _row(world, call, silent)
            assert {name: filled[name] for name in FACTS} == {name: shown[name] for name in FACTS}, call.id
            who = {"agent_name": "Ada the 2nd"} if silent.agent else {}
            assert json.loads(filled["tool_events"]) == dict.fromkeys(("start", "end"), {**who, **FROM_TRANSCRIPT})
        assert parse_utc(filled["ended_at"]) == ended


async def test_a_running_row_is_closed_with_what_it_lacks_and_nothing_else_changes(world):
    """Codex reports no end of a command that outlives its turn, or of a failed call."""
    session = await _began(world)
    long, failed = command("exec-1", "make"), mcp("exec-2")
    finished = _row(world, command("exec-first"), session)
    for call in (long, failed):
        await world.post(session.live("PreToolUse", call))
    opened = [_row(world, call, session) for call in (long, failed)]
    assert [row["status"] for row in opened] == ["running", "running"]
    ended = session.item(long.item)
    session.item(failed.but(status="failed", result=None, error={"message": "timed out"}).item)
    await world.post(session.live("Stop"))

    closed = [_row(world, call, session) for call in (long, failed)]
    assert [(row["status"], row["output_summary"], row["error"]) for row in closed] == [
        ("completed", "a.txt b.txt", None), ("error", "", "timed out")]
    assert parse_utc(closed[0]["ended_at"]) == ended
    filled = {"status", "output_summary", "error", "ended_at", "tool_events"}
    for before, after in zip(opened, closed, strict=True):
        assert {name for name in after if after[name] != before[name]} <= filled
        assert json.loads(after["tool_events"]) == {"start": {}, "end": FROM_TRANSCRIPT}
    assert _row(world, command("exec-first"), session) == finished


async def test_a_value_a_running_row_has_already_is_kept(world):
    session, call = await _began(world), command("exec-1")
    await world.post(session.live("PreToolUse", call))
    said = {"output_summary": "said before", "duration_ms": 7, "ended_at": utc_now() - timedelta(hours=2)}
    await world.repo.update_activity(_row(world, call, session)["id"], **said)
    before = _row(world, call, session)
    session.run(call)
    await world.post(session.live("Stop"))
    after = _row(world, call, session)
    assert after["status"] == "completed"
    assert {name: after[name] for name in said} == {name: before[name] for name in said}


async def test_a_call_the_file_has_no_end_of_stays_as_it_is(world):
    session = await _began(world)
    unknown, waiting = command("exec-gone"), function("call_1", "wait_agent")
    for call in (unknown, waiting):
        await world.post(session.live("PreToolUse", call))
    session.start(waiting)
    before = world.rows()
    await world.post(session.live("Stop"))
    assert world.rows() == before
    session.end(waiting, "{\"timed_out\": false}")
    await world.post(session.live("Stop"))
    assert [_row(world, call, session)["status"] for call in (unknown, waiting)] == ["running", "completed"]


LATE = {"start then end": ("PreToolUse", "PostToolUse"), "end then start": ("PostToolUse", "PreToolUse")}


@pytest.mark.parametrize("order", LATE.values(), ids=LATE)
async def test_events_that_come_after_the_file_was_read_change_nothing(world, order):
    session, call = await _began(world), spawn()
    session.run(call)
    await world.post(session.live("Stop"))
    before, dispatches = world.rows(), world.query("SELECT * FROM agent_dispatches")
    for event in order:
        await world.post(session.live(event, call))
    await world.post(session.live("Stop"))
    after = world.rows()
    assert after.keys() == before.keys()
    assert {name: after[row][name] for row in after for name in FACTS} == {
        name: before[row][name] for row in before for name in FACTS}
    assert world.query("SELECT * FROM agent_dispatches") == dispatches and len(dispatches) == 1


async def test_a_subagent_whose_events_were_all_lost_is_registered_and_nothing_of_the_present_changes(
        world, monkeypatch):
    session = await _began(world)
    lost = session.subagent()
    first, last = lost.run(command("exec-1")), lost.run(command("exec-2"))
    before = world.agents()
    given, update_agent = [], StorageRepository.update_agent

    async def update(self, agent_id, **fields):
        given.append(fields.get("status"))
        return await update_agent(self, agent_id, **fields)

    monkeypatch.setattr(StorageRepository, "update_agent", update)
    await world.post(lost.live("SubagentStop"))

    agents = world.agents()
    leader, child = agents["Codex Leader"], agents["Ada the 2nd"]
    assert {_row(world, call, lost)["agent_id"] for call in (first, last)} == {child["id"]}
    assert {name: child[name] for name in ("role", "source", "session_id", "cc_tool_use_id", "harness", "team_id",
                                           "project_id", "transcript_path", "harness_version", "status")} == {
        "role": "explorer", "source": "hook", "session_id": ROOT, "cc_tool_use_id": lost.thread_id, "harness": "codex",
        "team_id": leader["team_id"], "project_id": leader["project_id"], "transcript_path": str(lost.path),
        "harness_version": "0.180.0", "status": "waiting"}
    assert leader["project_id"] is not None and "busy" not in given
    assert child["last_active_at"] == _row(world, last, lost)["timestamp"]
    assert {name: row for name, row in agents.items() if name != "Ada the 2nd"} == before
    # Its next event finds it.
    await world.post(lost.live("PreToolUse", command("exec-3")))
    assert _row(world, command("exec-3"), lost)["agent_id"] == child["id"]


async def test_a_subagent_that_called_nothing_is_not_registered(world):
    session = await _began(world)
    idle = session.subagent().begin()
    await world.post(idle.live("SubagentStop"))
    assert list(world.agents()) == ["Codex Leader"]


async def test_the_calls_of_a_review_are_its_sessions_leaders(world):
    session = await _began(world)
    review, call = session.review(), command("exec-1")
    session.item(call.item, thread_id=review.thread_id)
    review.run(call)
    await world.post(session.live("Stop"))
    assert _row(world, call, session) is None  # mirrored there, but not that thread's
    await world.start()
    assert _row(world, call, session)["status"] == "completed"
    assert list(world.agents()) == ["Codex Leader"]


async def test_a_stop_reads_the_subagents_whose_own_stop_was_lost(world):
    session = await _began(world)
    child = session.subagent().begin()
    await world.post(child.live("SubagentStart"))
    call = child.run(command("exec-1"))
    await world.post(session.live("Stop"))
    assert _row(world, call, child)["status"] == "completed"


async def test_an_event_whose_thread_could_not_be_looked_up_still_has_its_file_read(world):
    session = await _began(world)
    call = session.run(command("exec-1"))
    answered = await world.post(session.live("Stop", observed=False))
    assert answered["reason"] == "codex_metadata_unavailable"
    assert _row(world, call, session)["status"] == "completed"


async def test_a_session_the_os_does_not_know_gets_nothing_until_it_does(world, tmp_path):
    """One that ran outside every registered project, or without the hooks, is not made up from its file."""
    stray = world.codex(thread_id=OTHER_ROOT, session_id=OTHER_ROOT, cwd=str(tmp_path / "elsewhere"))
    unseen = world.codex()
    for session in (stray, unseen):
        session.run(command("exec-1"))
        session.subagent(GRANDCHILD if session is stray else CHILD).run(command("exec-2"))
        await world.post(session.live("PreToolUse", command("exec-3")) if session is stray else session.live("Stop"))
        await world.post(session.live("Stop"))
    await world.start()
    assert (world.rows(), world.agents(), world.query("SELECT * FROM cc_transcript_positions")) == ({}, {}, [])
    await world.post(unseen.live("PreToolUse", command("exec-4")))  # known from here on
    await world.post(unseen.live("Stop"))
    assert _row(world, command("exec-1"), unseen)["status"] == "completed"


async def test_a_start_fills_in_what_was_missed_while_no_service_ran(world):
    known = await _began(world)
    missed = known.run(command("exec-down"), spawn())
    child = known.subagent()
    child.run(function("call_1", "spawn_agent"), command("exec-sub"))
    grandchild = child.subagent(GRANDCHILD, "Bo")
    deep = grandchild.run(command("exec-deep"))
    await world.start()
    first, agents = world.rows(), world.agents()
    assert {row["status"] for row in first.values()} == {"completed"} and len(first) == 6
    assert _row(world, missed, known) and _row(world, command("exec-sub"), child)["agent_id"] == \
        agents["Ada the 2nd"]["id"] and _row(world, deep, grandchild)["agent_id"] == agents["Bo"]["id"]
    await world.start()
    assert (world.rows(), world.agents()) == (first, agents)


async def test_a_start_reads_the_files_of_every_codex_home_a_session_reported(world, tmp_path):
    """``CODEX_HOME`` is of the session: the service may run with another."""
    elsewhere = Rollout(tmp_path / "another-codex", cwd=str(world.root)).begin()
    first = command("exec-first")
    await world.post({**elsewhere.live("PreToolUse", first), "codex_home_dir": str(elsewhere.folder)})
    elsewhere.run(first)
    await world.post(elsewhere.live("PostToolUse", first))
    missed = elsewhere.run(command("exec-down"))
    await world.start()
    assert _row(world, missed, elsewhere)["status"] == "completed"
    positions = world.query("SELECT * FROM cc_transcript_positions")
    await world.start()
    assert world.query("SELECT * FROM cc_transcript_positions") == positions != []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder closed to its user")
async def test_a_codex_home_that_cannot_be_read_costs_the_others_nothing(world, tmp_path):
    session, closed = await _began(world), tmp_path / "closed"
    elsewhere = Rollout(closed / "codex", cwd=str(world.root), thread_id=OTHER_ROOT, session_id=OTHER_ROOT).begin()
    await world.post({**elsewhere.live("PreToolUse", command("exec-first")), "codex_home_dir": str(elsewhere.folder)})
    missed = session.run(command("exec-down"))
    closed.chmod(0)
    try:
        await world.start()
    finally:
        closed.chmod(0o700)
    assert _row(world, missed, session)["status"] == "completed"


async def test_what_was_left_running_before_codex_files_were_read_is_not_swept_up(world):
    """The first start of a version that reads them goes back to no earlier session, and the time it
    takes calls from is not Claude Code's, which is older."""
    began = world.query("SELECT since FROM cc_transcript_cutoff WHERE id = 1")
    earlier = utc_now() - timedelta(hours=1)
    session = await _began(world, now=earlier)
    old, recent = command("exec-old"), command("exec-new")
    for call in (old, recent):
        await world.post(session.live("PreToolUse", call))
    session.run(old)
    os.utime(session.path, (earlier.timestamp(), earlier.timestamp()))
    await world.start()
    assert _row(world, old, session)["status"] == "running"
    session.now = utc_now()
    session.run(recent)
    await world.post(session.live("Stop"))
    assert [_row(world, call, session)["status"] for call in (old, recent)] == ["running", "completed"]
    cutoffs = world.query("SELECT * FROM cc_transcript_cutoff ORDER BY id")
    assert [row["id"] for row in cutoffs] == [1, 2] and [{"since": cutoffs[0]["since"]}] == began


async def test_an_archived_file_is_not_read_again(world, monkeypatch):
    session = await _began(world)
    session.run(command("exec-1"))
    await world.post(session.live("Stop"))
    archive = world.codex_home / "archived_sessions"
    archive.mkdir()
    shutil.move(session.path, archive / session.path.name)
    read = []
    monkeypatch.setattr(tool_call_reconcile, "_read", lambda path, *args: read.append(path))
    (position,) = world.query("SELECT * FROM cc_transcript_positions")
    await world.start()
    assert read == [] and world.query("SELECT * FROM cc_transcript_positions") == [position]
    (archive / session.path.name).unlink()
    await world.start()
    assert world.query("SELECT * FROM cc_transcript_positions") == []


async def test_the_positions_of_one_host_are_not_the_others_to_forget(world):
    session, claude = await _began(world), world.session()
    claude.run(Call("toolu_1"))
    await world.post(session.live("Stop"))
    await world.post(claude.live("Stop"))
    positions = world.query("SELECT * FROM cc_transcript_positions ORDER BY path")
    assert len(positions) == 2
    await world.start()
    assert world.query("SELECT * FROM cc_transcript_positions ORDER BY path") == positions


async def test_a_dispatch_whose_events_were_lost_is_recorded_as_live(world):
    live, missed = await _began(world, thread_id=OTHER_ROOT, session_id=OTHER_ROOT), await _began(world)
    call = spawn()
    for event in ("PreToolUse", "PostToolUse"):
        await world.post(live.live(event, call))
    missed.run(call)
    await world.post(missed.live("Stop"))
    shown, filled = (world.query(f"SELECT * FROM agent_dispatches WHERE session_id = '{session}'")
                     for session in (OTHER_ROOT, ROOT))
    assert len(shown) == len(filled) == 1
    same = ("kind", "call_id", "subject_host_id", "harness", "title", "agent_type", "model", "body_head")
    assert {name: filled[0][name] for name in same} == {name: shown[0][name] for name in same}
    assert (shown[0]["source"], filled[0]["source"]) == ("hook", "backfill")
    assert filled[0]["caller_agent_id"] == _row(world, call, missed)["agent_id"]


async def test_a_dispatch_the_database_refused_while_filling_in_is_filled_in_the_next_time(world, monkeypatch):
    """The live path lets such a record go, as Codex sends the completion again. A file is read once."""
    session = await _began(world)
    await world.post(session.live("Stop"))
    call, before = session.run(spawn()), world.query("SELECT * FROM cc_transcript_positions")

    async def refuse(self, record):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(AgentDispatchRepository, "record", refuse)
        await world.post(session.live("Stop"))
    assert world.query("SELECT * FROM cc_transcript_positions") == before and _row(world, call, session) is None
    await world.post(session.live("Stop"))
    assert _row(world, call, session)["status"] == "completed"
    assert [row["call_id"] for row in world.query("SELECT call_id FROM agent_dispatches")] == [call.id]


async def test_a_dispatch_the_database_refused_live_is_filled_in_where_codex_does_not_send_it_again(world, monkeypatch):
    session, call = await _began(world), spawn()
    await world.post(session.live("PreToolUse", call))
    session.run(call)

    async def refuse(self, record):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    with monkeypatch.context() as patch, pytest.raises(OperationalError):
        patch.setattr(AgentDispatchRepository, "record", refuse)
        await world.post({**session.live("PostToolUse", call), tool_call_records.SENT_ONCE: True})
    await world.post(session.live("Stop"))
    assert _row(world, call, session)["status"] == "completed"
    assert [row["call_id"] for row in world.query("SELECT call_id FROM agent_dispatches")] == [call.id]


async def test_a_dispatch_told_before_its_caller_is_known_is_recorded_once(world):
    session = world.codex().begin()
    call = session.run(spawn())
    await world.post({**session.live("PostToolUse", call, observed=False), "cwd": "/nowhere"})
    await world.post(session.live("PreToolUse", command("exec-1")))
    await world.post(session.live("Stop"))
    [dispatch] = world.query("SELECT call_id, caller_agent_id FROM agent_dispatches")
    assert dispatch == {"call_id": call.id, "caller_agent_id": world.agents()["Codex Leader"]["id"]}


def _decisions(world: World) -> list[tuple]:
    rows = world.query("SELECT type, data FROM events WHERE type LIKE 'decision.%' ORDER BY type")
    told = [(row["type"], json.loads(row["data"])) for row in rows]
    return [(kind, data.get("topic") or data["assigned_to"]) for kind, data in told]


@pytest.mark.parametrize("came", ["both", "end", "none", "before-its-caller-is-known"])
async def test_a_meeting_and_a_task_handed_out_are_told_once_whatever_events_came(world, came):
    """They are told of as the call starts; Codex names OS's tools in its own way."""
    calls = [mcp("exec-1", tool="meeting_create", arguments={"topic": "批 6", "participants": ["a"]}),
             mcp("exec-2", tool="task_run", arguments={"team_id": "t-1", "description": "补上缺的调用",
                                                       "title": "修补账", "assigned_to": "fixer"})]
    unknown = came == "before-its-caller-is-known"
    session = world.codex().begin() if unknown else await _began(world)
    for call in calls:
        if came in ("both", "before-its-caller-is-known"):
            start = session.live("PreToolUse", call, observed=not unknown)
            await world.post({**start, "cwd": "/nowhere"} if unknown else start)
        session.run(call)
        if came in ("both", "end"):
            await world.post(session.live("PostToolUse", call))
    if unknown:
        await world.post(session.live("PreToolUse", command("exec-3")))
    for _ in range(2):
        await world.post(session.live("Stop"))
        await world.start()
    assert _decisions(world) == [("decision.meeting_started", "批 6"), ("decision.task_assigned", "fixer")]


async def test_a_meeting_told_of_before_the_database_refused_its_calls_row_is_not_told_of_again(world, monkeypatch):
    session, call = await _began(world), mcp("exec-1", tool="meeting_create", arguments={"topic": "批 6"})

    async def refuse(self, **row):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    with monkeypatch.context() as patch, pytest.raises(OperationalError):
        patch.setattr(StorageRepository, "record_codex_tool_activity", refuse)
        await world.post(session.live("PreToolUse", call))
    assert _decisions(world) == [("decision.meeting_started", "批 6")]
    session.run(call)
    await world.post(session.live("Stop"))
    assert _row(world, call, session)["status"] == "completed" and len(_decisions(world)) == 1


async def test_a_name_declared_while_no_event_came_is_held_all_the_same(world):
    session = await _began(world)
    session.run(mcp("exec-1", tool="channel_identity", arguments={"name": "codex-a", "description": "tests"}))
    await world.post(session.live("Stop"))
    held = world.query(f"SELECT name FROM channel_session_names WHERE session_id = '{ROOT}' AND kind = 'declared'")
    assert held == [{"name": "codex-a"}]


async def test_a_long_read_goes_through_a_process_of_its_own_and_in_steps(world, monkeypatch):
    monkeypatch.setattr(tool_call_reconcile, "THREAD_BYTES", 2_000)
    monkeypatch.setattr(tool_call_reconcile, "CALLS_PER_READ", 7)
    session = await _began(world)
    calls = [session.run(command(f"exec-{n}", output=f"答 {n}")) for n in range(12)]
    await world.post(session.live("Stop"))
    assert [_row(world, call, session)["output_summary"] for call in calls] == [f"答 {n}" for n in range(12)]
    assert {_row(world, call, session)["turn_id"] for call in calls} == {TURN}


async def test_a_session_whose_leader_is_of_no_project_gets_no_calls(world):
    session = await _began(world)
    await world.repo.update_agent(world.agents()["Codex Leader"]["id"], project_id=None)
    call = session.run(command("exec-1"))
    await world.post(session.live("Stop", observed=False))
    assert _row(world, call, session) is None


async def test_two_leaders_of_a_session_are_a_doubt_that_gets_no_calls(world):
    session = await _began(world)
    leader = world.agents()["Codex Leader"]
    await world.repo.create_agent(team_id=leader["team_id"], name="another", role="leader", session_id=ROOT)
    call = session.run(command("exec-1"))
    await world.post(session.live("Stop"))
    assert _row(world, call, session) is None


async def test_a_thread_known_as_another_sessions_agent_gets_no_calls(world):
    session = await _began(world)
    leader, child = world.agents()["Codex Leader"], session.subagent()
    await world.repo.create_agent(team_id=leader["team_id"], name="Ada the 2nd", role="explorer", harness="codex",
                                  session_id=OTHER_ROOT, cc_tool_use_id=child.thread_id)
    call = child.run(command("exec-1"))
    await world.post(child.live("SubagentStop", observed=False))
    assert _row(world, call, child) is None


async def test_registering_a_subagent_that_an_event_registers_meanwhile_finds_that_row(world, monkeypatch):
    session = await _began(world)
    lost = session.subagent()
    call = lost.run(command("exec-1"))
    find, asked = StorageRepository.find_agent_by_cc_id, []

    async def find_too_early(self, cc_agent_id):
        if cc_agent_id == lost.thread_id and not asked:
            asked.append(cc_agent_id)
            await world.translator.handle_event(lost.live("PreToolUse", command("exec-2")))
            return None
        return await find(self, cc_agent_id)

    transcripts = codex_transcripts.CodexTranscripts(world.repo)
    monkeypatch.setattr(StorageRepository, "find_agent_by_cc_id", find_too_early)
    opened = await transcripts.open(str(lost.path))
    batch = codex_rollout_calls.read(str(lost.path), lost.thread_id, tool_call_reconcile.TranscriptPosition(),
                                     since=lost.now - timedelta(days=1), limit=10)
    owner = await opened.owner(batch)
    assert owner.id == world.agents()["Ada the 2nd"]["id"]
    store = TranscriptToolCallStore(world.repo.db_url)
    await store.record("k", batch.position, opened.rows, agent_id=owner.id, agent_name="", starts=batch.starts, ends=[])
    assert _row(world, call, lost)["agent_id"] == owner.id
