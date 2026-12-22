"""What some tool calls leave beside their activity row, when a hook event of theirs was lost.

The records of a session whose events were lost are compared, field by field, with those of
a session that made the same calls with every event arriving.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

from aiteam.api import event_bus, tool_call_reconcile
from aiteam.api.wake_push.observer import WakePushObserver
from aiteam.clock import parse_utc
from aiteam.hooks import send_event
from aiteam.services import tool_call_records
from aiteam.storage.agent_dispatches import AgentDispatchRepository
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import EventType
from tests.cc_transcripts import Call, Transcript
from tests.unit import _dispatch_receipts as receipts
from tests.unit.api._reconcile_world import ANOTHER, SESSION, World, open_world

QUESTIONS = [{"question": "Which way?", "header": "Way", "options": [{"label": "left"}, {"label": "right"}]}]
RECEIPT = """Workflow launched in background. Task ID: w1
Summary: Check the parts
Transcript dir: {folder}
Script file: /w/check.js
Run ID: wf_1234abcd-ef0
"""

CALLS = {
    "a dispatch in the background": Call(
        "toolu_1", "Agent", receipts.agent_input("Build it", "Build the thing. " * 200),
        receipts.agent_launched("a0b1c2d3", "Build it", "Build the thing. " * 200)),
    "a dispatch in the foreground": Call(
        "toolu_1", "Agent", receipts.agent_input("Look it up", "Where is it?"),
        receipts.agent_completed("a0b1c2d3", "Where is it?", "There.")),
    "a message that wakes": Call(
        "toolu_1", "SendMessage", {"to": "a0b1c2d3", "summary": "Go on", "message": "正文 " * 3000},
        receipts.message_resumed("a0b1c2d3")),
    "a message that waits": Call(
        "toolu_1", "SendMessage", {"to": "main", "message": {"type": "status", "text": "half way"}},
        receipts.message_queued("main")),
    "a question to the user": Call(
        "toolu_1", "AskUserQuestion", {"questions": QUESTIONS},
        {"questions": QUESTIONS, "answers": {"Which way?": "left"}}),
    "a plan put to the user": Call("toolu_1", "ExitPlanMode", {"plan": "First, " * 300}, {"plan": "First"}),
    "a meeting": Call(
        "toolu_1", "mcp__ai-team-os__meeting_create",
        {"topic": "Which way", "participants": ["a", "b"], "purpose": "decide"}, [{"type": "text", "text": "{}"}]),
    "a task run": Call(
        "toolu_1", "mcp__ai-team-os__task_run",
        {"title": "Mend it", "agent_name": "mender", "description": "why"}, "{}"),
    "a task stopped": Call("toolu_1", "TaskStop", {"task_id": "b7", "reason": "too long"}, {"message": "stopped"}),
    "a launch of Codex": Call(
        "toolu_1", "Bash", {"command": "codex exec --json 'check it'", "run_in_background": True},
        {"stdout": "", "stderr": "", "backgroundTaskId": "b8"}),
}
# The events that did arrive.
ARRIVED = {"the whole call": (), "its end": ("PreToolUse",), "its start": ("PostToolUse",)}


@pytest_asyncio.fixture()
async def world(tmp_path, migrated_db, monkeypatch):
    async with open_world(tmp_path, migrated_db, monkeypatch) as world:
        yield world


def _records(world: World, session_id: str) -> dict[str, list[dict]]:
    """What the calls of a session left beside their rows, in words that name no session."""
    agents = {row["id"]: row["name"] for row in world.query("SELECT id, name FROM agents")}
    events = [{**row, "data": json.loads(row["data"])} for row in world.query(
        f"SELECT id, type, source, data, entity_id, entity_type, state_snapshot, timestamp FROM events "
        f"WHERE json_extract(data, '$.session_id') = '{session_id}' AND type != 'cc.session_end' ORDER BY type, id")]
    dispatches = world.query(f"SELECT * FROM agent_dispatches WHERE session_id = '{session_id}' ORDER BY kind")
    for row in dispatches:
        row["caller_agent_id"] = agents[row["caller_agent_id"]]
    launches = [json.loads(row["payload"]) for row in world.query("SELECT payload FROM codex_exec_launches")]
    launches = [row for row in launches if row["caller_session_id"] == session_id]
    text = json.dumps({"events": events, "dispatches": dispatches, "launches": launches}, ensure_ascii=False)
    return json.loads(text.replace(session_id, "<session>"))


# When something happened, who recorded it, and ids derived from the session.
_VARIES = {"id", "timestamp", "occurred_at", "source", "launch_id", "started_at", "finished_at", "updated_at",
           "created_at", "pre_seen", "origin_node"}


def _facts(records: dict[str, list[dict]]) -> dict[str, list[dict]]:
    facts = {kind: [{key: value for key, value in row.items() if key not in _VARIES} for row in rows]
             for kind, rows in records.items()}
    for event in facts["events"]:
        event["data"] = {key: value for key, value in event["data"].items() if key != "recorded_from"}
    return facts


async def _play(world: World, session: Transcript, call: Call, arrived: tuple[str, ...]) -> tuple:
    """The call is made; only these events of it arrive. When it started and ended."""
    started = session.start(call)
    if "PreToolUse" in arrived:
        await world.post(session.live("PreToolUse", call))
    ended = session.end(call)
    if "PostToolUse" in arrived:
        await world.post(session.live("PostToolUse", call) | {"duration_ms": 250})
    return started, ended


@pytest.mark.parametrize("arrived", ARRIVED.values(), ids=ARRIVED)
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
async def test_a_lost_event_leaves_what_it_would_have_left(world, call, arrived):
    live, lossy = world.session(ANOTHER), world.session()
    await _play(world, live, call, ("PreToolUse", "PostToolUse"))
    started, ended = await _play(world, lossy, call, arrived)
    await world.post(lossy.live("Stop"))

    as_it_happened, made_up = _records(world, ANOTHER), _records(world, SESSION)
    assert any(as_it_happened.values())
    assert _facts(made_up) == _facts(as_it_happened)

    told_at = {"PreToolUse": started, "PostToolUse": ended}
    start_events = {"cc.task_stopped", "decision.meeting_started", "decision.task_assigned"}
    for event in made_up["events"]:
        phase = "PreToolUse" if event["type"] in start_events else "PostToolUse"
        assert ("recorded_from" in event["data"]) == (phase not in arrived)
        if phase not in arrived:
            assert event["data"]["recorded_from"] == "transcript" and parse_utc(event["timestamp"]) == told_at[phase]
    for row in made_up["dispatches"]:
        assert row["source"] == ("hook" if "PostToolUse" in arrived else "backfill")
        if "PostToolUse" not in arrived:
            began = row["kind"] == "dispatch" and "foreground" in _name(call)
            assert parse_utc(row["occurred_at"]) == (started if began else ended)

    # And nothing more, however often it is read again.
    await world.start()
    await world.post(lossy.live("SessionEnd"))
    assert _records(world, SESSION) == made_up and _records(world, ANOTHER) == as_it_happened


def _name(call: Call) -> str:
    return next(name for name, known in CALLS.items() if known is call)


async def test_a_lost_failure_leaves_what_it_would_have_left(world):
    """A failed dispatch or message is none; a failed launch of Codex is one that failed."""
    live, lossy = world.session(ANOTHER), world.session()
    for tool in ("Agent", "SendMessage", "AskUserQuestion", "Bash"):
        kind = next(call for call in CALLS.values() if call.tool == tool)
        call = Call(f"toolu_{tool}", tool, kind.input, text="refused", failed=True)
        live.start(call)
        await world.post(live.live("PreToolUse", call))
        live.end(call)
        await world.post(live.live("PostToolUseFailure", call))
        lossy.run(call)
    await world.post(lossy.live("Stop"))
    made_up = _records(world, SESSION)
    assert _facts(made_up) == _facts(_records(world, ANOTHER))
    assert (made_up["events"], made_up["dispatches"]) == ([], [])
    assert [row["execution_failed"] for row in made_up["launches"]] == [True]


async def test_a_lost_workflow_start_is_a_run_of_its_time(world, tmp_path):
    session = world.session()
    folder = session.path.with_suffix("") / "subagents" / "workflows" / "wf_1234abcd-ef0"
    script = "export const meta = {name: 'check', phases: [{title: 'Look'}, {title: 'Tell'}]}\nawait agent('x')"
    call = Call("toolu_1", "Workflow", {"script": script}, RECEIPT.format(folder=folder))
    started, ended = await _play(world, session, call, ())
    await world.post(session.live("Stop"))

    (run,) = world.query("SELECT * FROM workflow_runs")
    assert (run["wf_id"], run["session_id"], run["status"]) == ("wf_1234abcd-ef0", SESSION, "running")
    assert (run["name"], run["planned_agent_count"]) == ("check", 1)
    events = {row["type"]: row for row in _records(world, SESSION)["events"]}
    assert set(events) == {"workflow.planned", "workflow.started"}
    assert parse_utc(events["workflow.planned"]["timestamp"]) == started
    assert parse_utc(events["workflow.started"]["timestamp"]) == ended
    assert events["workflow.planned"]["data"]["phases"] == ["Look", "Tell"]
    assert {row["data"]["recorded_from"] for row in events.values()} == {"transcript"}


async def test_a_lost_declaration_names_the_session_unless_a_later_one_did(world):
    lossy, both = world.session(), world.session(ANOTHER, tick=timedelta(milliseconds=1))  # over before the later one
    lossy.run(Call("toolu_1", "mcp__ai-team-os__channel_identity", {"name": "builder-one"}))
    both.run(Call("toolu_1", "mcp__ai-team-os__channel_identity", {"name": "first"}))
    later = Call("toolu_2", "mcp__ai-team-os__channel_identity", {"name": "second"})
    await _play(world, both, later, ("PreToolUse", "PostToolUse"))
    for session in (lossy, both):
        await world.post(session.live("Stop"))
    names = [await ChannelIdentityStore(world.repo.db_url).get(session) for session in (SESSION, ANOTHER)]
    assert [identity.declared_name for identity in names] == ["builder-one", "second"]


async def test_a_subagents_lost_calls_are_recorded_as_its_own(world):
    calls = [Call("toolu_1", "SendMessage", {"to": "main", "message": "half way"}, {"success": True}),
             Call("toolu_2", "SubagentHandback", {"message": "All done."}, receipts.HANDBACK_DELIVERED)]
    for session, arrived in ((world.session(ANOTHER), ("PreToolUse", "PostToolUse")), (world.session(), ())):
        agent = session.subagent("a0b1c2d3", "builder")
        if arrived:
            await world.post(agent.live("SubagentStart"))
        for call in calls:
            await _play(world, agent, call, arrived)
        await world.post(agent.live("SubagentStop"))
    records = _records(world, SESSION)
    assert _facts(records) == _facts(_records(world, ANOTHER))
    assert [event["data"]["sender"] for event in records["events"]] == ["builder"]
    (handback,) = records["dispatches"]
    assert (handback["caller_agent_id"], handback["subject_host_id"], handback["body_head"]) == (
        "builder", "a0b1c2d3", "All done.")


async def test_a_call_that_ends_long_after_it_was_read_is_still_known_by_its_start(world):
    """Its end is lost and read by another service than its start, thousands of lines on."""
    session, call = world.session(), CALLS["a dispatch in the foreground"]
    started = session.start(call)
    await world.post(session.live("Stop"))
    assert _records(world, SESSION)["dispatches"] == []
    for n in range(300):
        session.run(Call(f"toolu_other_{n}"))
    await world.start()
    ended = session.end(call)
    await world.start()
    records = _records(world, SESSION)["dispatches"]
    assert [(row["kind"], row["title"], parse_utc(row["occurred_at"])) for row in records] == [
        ("dispatch", "Look it up", started), ("handback", "Look it up", ended)]
    assert [json.loads(row["open"]) for row in world.query("SELECT open FROM cc_transcript_positions")] == [{}]


async def test_what_is_made_up_for_is_no_news(world, monkeypatch):
    """Nothing is shown live, nobody is woken and nobody comes to life by it."""
    session = world.session()
    await world.post(session.live("PreToolUse", Call("toolu_0")))
    await world.post(session.live("SessionEnd"))
    before = world.agents()
    announced, woken = [], []

    async def announce(*args, **kwargs):
        announced.append(args)

    async def observe(self, payload, **kwargs):
        woken.append(payload)

    monkeypatch.setattr(event_bus, "_announce", announce)
    monkeypatch.setattr(WakePushObserver, "observe", observe)
    for n, call in enumerate(CALLS.values()):
        session.run(Call(f"toolu_1{n}", call.tool, call.input, call.response))
    await world.start()
    assert len(_records(world, SESSION)["events"]) == 7 and len(_records(world, SESSION)["dispatches"]) == 4
    assert (announced, woken) == ([], [])
    assert world.agents() == before


async def test_events_and_transcript_racing_leave_one_of_each_record(world):
    session = world.session()
    kinds = [CALLS[name] for name in ("a message that wakes", "a task stopped", "a dispatch in the background")]
    calls = [Call(f"toolu_{n}", kind.tool, kind.input, kind.response) for n, kind in enumerate(kinds * 10)]
    await world.post(session.live("PreToolUse", Call("toolu_first")))
    order = random.Random(11)

    async def events(call: Call) -> None:
        for event in ("PreToolUse", "PostToolUse"):
            await asyncio.sleep(order.random() / 50)
            await world.translator.handle_event(session.live(event, call))

    async def transcript() -> None:
        for call in calls:
            session.run(call)
            await world.translator.handle_event(session.live("Stop"))

    await asyncio.gather(transcript(), *map(events, calls))
    await world.post(session.live("Stop"))
    records = _records(world, SESSION)
    assert sorted(event["type"] for event in records["events"]) == ["cc.message_sent"] * 10 + ["cc.task_stopped"] * 10
    assert sorted((row["kind"], row["call_id"]) for row in records["dispatches"]) == sorted(
        ("wake" if call.tool == "SendMessage" else "dispatch", call.id) for call in calls if call.tool != "TaskStop")


async def test_a_call_the_host_turned_down_happened_only_in_the_transcript(world):
    session = world.session()
    call = session.run(Call("toolu_1", "TaskStop", {}, failed=True,
                            text="<tool_use_error>Missing required parameter: task_id</tool_use_error>"))
    await world.post(session.live("Stop"))
    assert world.row(call)["status"] == "error"
    assert _records(world, SESSION)["events"] == []


async def test_a_session_outside_every_project_leaves_no_records(world, tmp_path):
    stray = world.session(cwd=str(tmp_path / "elsewhere"))
    for n, call in enumerate(CALLS.values()):
        stray.run(Call(f"toolu_1{n}", call.tool, call.input, call.response))
    await world.start()
    assert not any(_records(world, SESSION).values())


async def test_a_database_that_takes_no_record_is_asked_again(world, monkeypatch):
    """A transcript is not read on past a call whose records were refused; nor is a live end marked."""
    session = world.session()
    lost, live = (Call(f"toolu_{n}", "SendMessage", {"to": "main", "message": "hi"}, receipts.message_resumed("a0"))
                  for n in range(2))
    await world.post(session.live("PreToolUse", live))
    session.run(lost)
    session.run(live)

    async def refuse(self, record):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(AgentDispatchRepository, "record", refuse)
        with pytest.raises(OperationalError):
            await world.post(session.live("PostToolUse", live))
        await world.post(session.live("Stop"))
    assert world.row(live)["status"] == "running" and _records(world, SESSION)["dispatches"] == []
    await world.post(session.live("Stop"))
    records = _records(world, SESSION)
    assert sorted(row["call_id"] for row in records["dispatches"]) == [lost.id, live.id]
    assert len(records["events"]) == 2


@pytest.mark.parametrize("tool", sorted(tool_call_records.IGNORED_TOOLS))
async def test_a_tool_the_os_records_nothing_of_is_not_made_up_for(world, tool):
    session = world.session()
    session.run(Call("toolu_1", tool, {"query": "x"}))
    kept = session.run(Call("toolu_2"))
    await world.post(session.live("Stop"))
    assert list(world.rows().values()) == [world.row(kept)]


def test_the_tools_nothing_is_recorded_of_are_those_the_hook_script_drops():
    assert tool_call_records.IGNORED_TOOLS == send_event._INERT_TOOLS


@pytest.mark.parametrize(("payload", "leaves"), [
    ({"tool_name": "SendMessage"}, True),
    ({"tool_name": "mcp__ai-team-os__meeting_create"}, True),
    ({"tool_name": "mcp__another__meeting_create"}, False),
    ({"tool_name": "Bash", "tool_input": {"command": "codex exec 'x'"}}, True),
    ({"tool_name": "Bash", "tool_input": {"command": "cat codex.md"}}, False),
    ({"tool_name": "Read"}, False),
    ({}, False),
], ids=["host tool", "own tool", "another server's", "launch", "no launch", "plain", "no name"])
def test_which_calls_leave_records(payload, leaves):
    assert tool_call_records.leaves_records(payload) is leaves


def test_every_event_a_call_makes_is_of_a_known_type():
    for _, event_type, _ in tool_call_records._EVENTS.values():
        EventType(event_type)


async def test_only_the_calls_that_leave_records_are_carried_whole(world, monkeypatch):
    session, waits = world.session(), CALLS["a message that waits"]
    plain = session.run(Call("toolu_1", "Write", {"file_path": "/w/a", "content": "x" * 100_000}))
    lost = session.run(Call("toolu_2", waits.tool, waits.input, waits.response))
    await _play(world, session, Call("toolu_3", waits.tool, waits.input), ("PreToolUse", "PostToolUse"))
    carried, payloads = [], tool_call_reconcile._payloads
    monkeypatch.setattr(tool_call_reconcile, "_payloads", lambda *args: carried.extend(payloads(*args)) or carried)
    await world.post(session.live("Stop"))
    assert [(payload["hook_event_name"], payload["tool_use_id"]) for payload, _ in carried] == [
        ("PreToolUse", lost.id), ("PostToolUse", lost.id)]
    assert world.row(plain)["status"] == "completed"
