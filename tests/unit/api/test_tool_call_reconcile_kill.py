"""Fault injection: the service is killed (SIGKILL) while tool calls run, while it handles
their events, and while it is filling in calls from transcripts.

Every service here is a real process on a temporary home and database, on a port of the
system's choosing. The host goes on writing its transcripts while no service runs; after the
restart every call of the session has its one row, and what it leaves beside it once,
whatever moment the kill hit.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from aiteam.ids import cc_tool_activity_id
from aiteam.services.tool_call_text import output_summary
from tests.cc_transcripts import Call, Transcript
from tests.unit import _dispatch_receipts as receipts

pytestmark = pytest.mark.skipif(os.name == "nt", reason="no SIGKILL to end a service with")

SESSION = "11111111-2222-4333-8444-555555555555"
SRC = Path(__file__).resolve().parents[3] / "src"
DEADLINE_S = 60.0  # for a busy machine; what is waited for takes a second or two

SERVE = """
import uvicorn
uvicorn.run("aiteam.api.app:create_app", factory=True, host="127.0.0.1", port=0)
"""
# The same service, reading five lines of calls at a time and killed at its third write: once it
# is through, or before it.
DIES = """
import os, signal
from aiteam.api import hook_translator, tool_call_reconcile
from aiteam.storage import agent_dispatches, transcript_tool_calls as store
from aiteam.storage.repository import StorageRepository
tool_call_reconcile.CALLS_PER_READ = 5
writes, write = [], {place}
async def die_at_the_third(*args, **kwargs):
    writes.append(1)
    if len(writes) < 3 or {through}:
        written = await write(*args, **kwargs)
    if len(writes) == 3:
        os.kill(os.getpid(), signal.SIGKILL)
    return written
{place} = die_at_the_third
""" + SERVE
MOMENTS = {
    # The rows of the third read are in the transaction, its position is not, nothing is committed.
    "inside a write": DIES.format(place="store._close", through=True),
    # The third read is committed, the fourth not begun.
    "between two reads": DIES.format(place="store.TranscriptToolCallStore.record", through=True),
    # What lost events leave beside the rows of a read is recorded in part, or whole; its rows are not.
    "between two dispatches": DIES.format(place="agent_dispatches.AgentDispatchRepository.record", through=True),
    "before a wake": DIES.format(place="agent_dispatches.AgentDispatchRepository.record", through=False),
    "between two lost events": DIES.format(place="hook_translator.HookTranslator._record_lost_event", through=True),
}
# Killed as it handles the third tool event: what it leaves beside its row is there, the row is not;
# or the row is there too, and says nothing yet of the event (as no row of v1.19.0 does).
DIES_HANDLING = DIES.format(place="StorageRepository.record_cc_tool_activity", through=False)
DIES_MARKING = DIES.format(place="StorageRepository.keep_tool_event", through=False)
# Calls that leave records, each of its own kind of record.
KINDS = [
    ("Agent", receipts.agent_input("Look it up", "Where?"), receipts.agent_completed("a0", "Where?", "There.")),
    ("Bash", {"command": "ls"}, {"stdout": "a.txt"}),
    ("SendMessage", {"to": "a0", "message": "Go on"}, receipts.message_resumed("a0")),
    ("TaskStop", {"task_id": "b7"}, {"message": "stopped"}),
    ("AskUserQuestion", {"questions": [{"question": "Which?"}]}, {"answers": {"Which?": "left"}}),
]


def _calls(n: int) -> list[Call]:
    return [Call(f"toolu_{i}", *KINDS[i % len(KINDS)]) for i in range(n)]


def _once_each(machine: Machine, calls: list[Call]) -> None:
    """The records these calls leave are there, each once."""
    ids = {tool: sorted(call.id for call in calls if call.tool == tool) for tool, *_ in KINDS}
    dispatches = machine.query("SELECT kind, call_id FROM agent_dispatches")
    assert sorted((row["kind"], row["call_id"]) for row in dispatches) == sorted(
        [(kind, call_id) for kind in ("dispatch", "handback") for call_id in ids["Agent"]]
        + [("wake", call_id) for call_id in ids["SendMessage"]])
    events = [row["type"] for row in machine.query(
        "SELECT type FROM events WHERE type IN ('cc.message_sent', 'cc.task_stopped', 'decision.user_asked')")]
    assert {event: events.count(event) for event in set(events)} == {
        "cc.message_sent": len(ids["SendMessage"]), "cc.task_stopped": len(ids["TaskStop"]),
        "decision.user_asked": len(ids["AskUserQuestion"])}


class Machine:
    """A home with a registered project, Claude Code's config folder and the service's database."""

    def __init__(self, folder: Path) -> None:
        self.project = folder / "project"
        self.config = folder / "config"
        self.database = folder / "aiteam.db"
        self.home = folder / "home"
        self.log = folder / "service.log"
        for path in (self.project, self.config / "projects", self.home / ".aiteam"):
            path.mkdir(parents=True)

    @contextlib.contextmanager
    def service(self, code: str = SERVE) -> Iterator[Service]:
        env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config),
               "AITEAM_DB_PATH": str(self.database), "AITEAM_DIAGNOSTICS_ENABLED": "0", "PYTHONPATH": str(SRC),
               "PATH": os.defpath}  # no codex there for its account monitor to start
        with self.log.open("w", encoding="utf-8") as log:
            process = subprocess.Popen([sys.executable, "-c", code], env=env, cwd=self.home, stdout=log, stderr=log)
        try:
            yield Service(process, self.log)
        finally:
            process.kill()
            process.wait(30)

    def query(self, sql: str) -> list[dict]:
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql)]

    def rows(self) -> dict[str, dict]:
        return {row["id"]: row for row in self.query("SELECT * FROM agent_activities")}

    def session(self) -> Transcript:
        return Transcript.main(self.config / "projects", SESSION, cwd=str(self.project))


class Service:
    def __init__(self, process: subprocess.Popen, log: Path) -> None:
        self.process = process
        self._log = log
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        self._url = ""

    def post(self, path: str, body: dict) -> dict:
        if not self._url:
            _until(self._listening)
        request = urllib.request.Request(self._url + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        with self._open(request, timeout=DEADLINE_S) as response:
            return json.loads(response.read())

    def hook(self, payload: dict) -> dict:
        return self.post("/api/hooks/event", payload)

    def _listening(self) -> bool:
        text = self._log.read_text(encoding="utf-8")
        assert self.process.poll() is None, text
        found = re.search(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", text)
        self._url = found.group(1) if found else ""
        return bool(self._url)


def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not done():
        assert time.monotonic() < deadline, "it never came to that"
        time.sleep(0.05)


def _all_ended(machine: Machine, calls: int) -> Callable[[], bool]:
    return lambda: sum(row["status"] != "running" for row in machine.rows().values()) >= calls


@pytest.fixture()
def machine(tmp_path) -> Machine:
    return Machine(tmp_path)


def test_killed_with_a_call_running_every_call_of_the_session_is_there_after_the_restart(machine):
    seen, running = Call("toolu_seen"), Call("toolu_running", response={"stdout": "done meanwhile"})
    with machine.service() as service:
        service.post("/api/projects", {"name": "project", "root_path": str(machine.project)})
        session = machine.session()
        service.hook(session.live("SessionStart") | {"source": "startup"})
        session.start(seen)
        service.hook(session.live("PreToolUse", seen))
        session.end(seen)
        service.hook(session.live("PostToolUse", seen))
        session.start(running)
        service.hook(session.live("PreToolUse", running))
        before = machine.rows()
        assert {row["status"] for row in before.values()} == {"completed", "running"}
        service.process.kill()
        service.process.wait(30)

    # No service: the call ends, the session goes on, a sub-agent works.
    session.end(running)
    missed = [session.run(Call(f"toolu_{n}", failed=n % 5 == 0)) for n in range(20)]
    agent = session.subagent("a0b1c2d3", "builder")
    theirs = [agent.run(Call(f"toolu_sub_{n}")) for n in range(5)]
    going_on = Call("toolu_going_on")
    session.start(going_on)

    calls = [seen, running, *missed, *theirs]
    with machine.service():
        _until(_all_ended(machine, len(calls)))
        _until(lambda: len(machine.rows()) == len(calls) + 1)
        after = machine.rows()
    ids = {call.id: cc_tool_activity_id(SESSION, call.id) for call in [*calls, going_on]}
    assert set(after) == set(ids.values())  # every call, each once
    assert after[ids["toolu_seen"]] == before[ids["toolu_seen"]]
    closed = after[ids["toolu_running"]]
    assert (closed["status"], closed["output_summary"]) == ("completed", "done meanwhile")
    assert closed["timestamp"] == before[ids["toolu_running"]]["timestamp"]
    assert [after[ids[call.id]]["status"] for call in missed] == [
        "error" if call.failed else "completed" for call in missed]
    assert after[ids["toolu_going_on"]]["status"] == "running"
    leaders = {after[ids[call.id]]["agent_id"] for call in [seen, running, *missed]}
    (builder,) = {after[ids[call.id]]["agent_id"] for call in theirs}
    assert len(leaders) == 1 and builder not in leaders


@pytest.mark.parametrize("dies", MOMENTS.values(), ids=MOMENTS)
def test_killed_while_filling_in_calls_the_next_start_ends_with_the_same_rows(machine, dies):
    with machine.service() as service:  # a first start, from which on calls are taken from transcripts
        service.post("/api/projects", {"name": "project", "root_path": str(machine.project)})
    session = machine.session()
    calls = [session.run(call) for call in _calls(20)]
    with machine.service(dies) as service:
        service.process.wait(DEADLINE_S)
        assert service.process.returncode == -9
    part = machine.rows()
    assert len(part) < len(calls)

    with machine.service():
        _until(_all_ended(machine, len(calls)))
        rows = machine.rows()
    assert set(rows) == {cc_tool_activity_id(SESSION, call.id) for call in calls}
    for call in calls:
        row = rows[cc_tool_activity_id(SESSION, call.id)]
        assert (row["status"], row["output_summary"], row["duration_ms"]) == (
            "completed", output_summary(call.response), 250)
    ended_before = {row_id: row for row_id, row in part.items() if row["status"] == "completed"}
    assert ended_before.items() <= rows.items()  # what was written before the kill is as it was
    _once_each(machine, calls)


def test_killed_while_handling_an_event_its_records_are_there_once(machine):
    """The dispatch is recorded and its row not closed: the transcript closes it and adds no second one."""
    calls = _calls(5)
    with machine.service() as service:
        service.post("/api/projects", {"name": "project", "root_path": str(machine.project)})
    session = machine.session()
    dispatch, *others = calls
    message = next(call for call in others if call.tool == "SendMessage")
    with machine.service(DIES_HANDLING) as service:
        service.hook(session.live("SessionStart") | {"source": "startup"})
        session.start(dispatch)
        service.hook(session.live("PreToolUse", dispatch))
        session.start(message)
        service.hook(session.live("PreToolUse", message))
        session.end(dispatch)
        with pytest.raises(OSError):  # the connection goes with the service
            service.hook(session.live("PostToolUse", dispatch))
        service.process.wait(DEADLINE_S)
        assert service.process.returncode == -9
    assert len(machine.query("SELECT * FROM agent_dispatches")) == 2
    assert {row["status"] for row in machine.rows().values()} == {"running"}

    session.end(message)
    for call in others:
        if call is not message:
            session.run(call)
    with machine.service():
        _until(_all_ended(machine, len(calls)))
    assert len(machine.rows()) == len(calls)
    _once_each(machine, calls)
    assert {row["source"] for row in machine.query("SELECT source FROM agent_dispatches WHERE kind != 'wake'")} == {
        "hook"}  # as recorded before the kill


def test_killed_before_a_start_is_marked_what_its_end_leaves_is_made_up_for(machine):
    """The row is there without a mark, running: its end never came."""
    calls = _calls(5)
    first, message = calls[1], calls[2]
    with machine.service() as service:
        service.post("/api/projects", {"name": "project", "root_path": str(machine.project)})
    session = machine.session()
    with machine.service(DIES_MARKING) as service:
        service.hook(session.live("SessionStart") | {"source": "startup"})
        session.start(first)
        service.hook(session.live("PreToolUse", first))
        session.end(first)
        service.hook(session.live("PostToolUse", first))
        session.start(message)
        with pytest.raises(OSError):
            service.hook(session.live("PreToolUse", message))
        service.process.wait(DEADLINE_S)
        assert service.process.returncode == -9
    row = machine.rows()[cc_tool_activity_id(SESSION, message.id)]
    assert (row["status"], row["tool_events"]) == ("running", None)

    session.end(message)
    for call in calls:
        if call not in (first, message):
            session.run(call)
    with machine.service():
        _until(_all_ended(machine, len(calls)))
    _once_each(machine, calls)
