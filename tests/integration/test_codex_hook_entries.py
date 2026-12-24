"""Codex's hook events over its MCP connection against the hook processes they replace: same rows, same answer.

Real API processes on temporary databases, and a Codex home of the session's own. One side gets
every event the way the command form of the registration sends it (surface.py): a process each, with
the payload on stdin. The other side gets it as a call of the hook tool on the MCP connection, with
the arguments Codex fills in from the payload. A session's start is a process on both.

The events are those of a real session, recorded on both routes at once (Codex 0.179): the arguments
of the call were the payload on stdin, field for field, but for the sub-agent's own tool calls, whose
payload also names the sub-agent. Ids, paths, texts and the model are stand-ins.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from aiteam.hooks import hook_core
from aiteam.mcp.codex_hooks import EVENTS, TOOL
from aiteam.services import codex_hook_readiness
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from tests.codex_rollouts import CodexCall, Rollout, command
from tests.integration.test_cc_hook_entries import Side, heard, kept_files, snapshot
from tests.mcp_wire import McpWire

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Codex adapter requires POSIX")

ADAPTER = Path(__file__).resolve().parents[2] / "plugin" / "harness" / "codex"
REGISTERED = runpy.run_path(str(ADAPTER / "surface.py"))["render_manifest"]()["hooks"]
_COMMAND = re.compile(r"'\{\{CODEX_HOOKS_DIR\}\}/(\w+\.py)'(.*)")
# How long the hook processes wait for the API before they say less, or drop the event.
_WAITS = re.compile(r"((?:^_?[A-Z_]*(?:TIMEOUT|BUDGET)(?:_SECONDS)? = )|\btimeout=)(\d+\.\d+)", re.MULTILINE)

ROOT_THREAD = "01a2a000-0000-7000-8000-00000000a001"
CHILD = "01a2a000-0000-7000-8000-00000000c001"
REVIEW = "01a2a000-0000-7000-8000-00000000e001"
UNKNOWN = "01a2a000-0000-7000-8000-00000000f001"
TURN, CHILD_TURN = "01a2a000-0000-7000-8000-00000000a0f1", "01a2a000-0000-7000-8000-00000000c0f1"
NO_SERVICE = "http://127.0.0.1:9"

_THREADS = """CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, source TEXT NOT NULL,
 agent_nickname TEXT, agent_role TEXT, agent_path TEXT, model TEXT, cli_version TEXT NOT NULL DEFAULT '')"""


def _sent_out_by(parent: str) -> str:
    return json.dumps({"subagent": {"thread_spawn": {
        "parent_thread_id": parent, "depth": 1, "agent_path": "/root/probe_sub", "agent_nickname": "Curie",
        "agent_role": "default"}}})


def _patient_hooks(folder: Path) -> Path:
    """The adapter's scripts, with twenty times the wait: what they say is compared here, not how soon."""
    shutil.copytree(ADAPTER / "hooks", folder, ignore=shutil.ignore_patterns("__pycache__"))
    longer = 0
    for script in folder.glob("*.py"):
        text, found = _WAITS.subn(lambda wait: f"{wait[1]}{float(wait[2]) * 20}", script.read_text(encoding="utf-8"))
        script.write_text(text, encoding="utf-8")
        longer += found
    assert longer >= 10, "the scripts name their limits differently now"
    return folder


class CodexSide(Side):
    """An API process with a home folder that also holds a Codex home, its state database and session logs."""

    def __init__(self, root: Path, database: Path) -> None:
        super().__init__(root, database, _patient_hooks(root / "hooks"))
        self.codex = root / "home" / ".codex"
        self.logs = self.codex / "sessions" / "2026" / "12" / "21"
        self.logs.mkdir(parents=True)
        (self.codex / "config.toml").write_text(
            f'[mcp_servers.ai-team-os]\nurl = "{self.api.url}/mcp/"\n', encoding="utf-8")
        with closing(sqlite3.connect(self.codex / "state_5.sqlite")) as state, state:
            state.execute(_THREADS)
            state.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)", [
                (ROOT_THREAD, str(self.log(ROOT_THREAD)), "cli", None, None, "/root", "codex-model-a", "0.179.0"),
                (CHILD, str(self.log(CHILD)), _sent_out_by(ROOT_THREAD), "Curie", "default", "/root/probe_sub",
                 "codex-model-a", "0.179.0"),
                (REVIEW, str(self.log(REVIEW)), json.dumps({"subagent": "review"}), None, None, None,
                 "codex-model-b", "0.179.0")])
        for thread in (ROOT_THREAD, CHILD, REVIEW):
            self.log(thread).write_text("", encoding="utf-8")
        self.wire: McpWire | None = None

    def log(self, thread: str) -> Path:
        return self.logs / f"rollout-2026-12-21T20-55-48-{thread}.jsonl"

    def event(self, name: str, *, thread: str = ROOT_THREAD, **fields: object) -> dict:
        """The payload of an event of ``thread``, as Codex writes it."""
        logged = ROOT_THREAD if name == "SubagentStop" else thread
        return {"session_id": ROOT_THREAD, "turn_id": CHILD_TURN if thread == CHILD else TURN,
                "transcript_path": str(self.log(logged)), "cwd": str(self.project), "hook_event_name": name,
                "model": "codex-model-a", "permission_mode": "default", **fields}

    def by_codex_processes(self, payload: dict, thread: str = ROOT_THREAD, api_url: str = "") -> dict:
        """Every command registered for the event, in order; all that they say."""
        named = {"agent_id": thread, "agent_type": "default"} if thread == CHILD else {}
        commands = [_COMMAND.search(hook["command"]).groups()
                    for group in REGISTERED[payload["hook_event_name"]] for hook in group["hooks"]]
        return heard([self.process(script, *arguments.split(), payload={**payload, **named}, api_url=api_url)
                      for script, arguments in commands], self.root)

    def by_connection(self, payload: dict, thread: str = ROOT_THREAD) -> dict:
        """The event as a call on the session's MCP connection, with the arguments its registration lists."""
        if payload["hook_event_name"] not in EVENTS:
            return self.by_codex_processes(payload, thread)
        self.wire = self.wire or McpWire(self.api.port)
        said = self.wire.call(TOOL, _listed(payload), {"threadId": thread, "progressToken": 1})
        assert not said.get("isError"), said
        [content] = said["content"]
        return heard([json.loads(content["text"])] if content["text"] else [], self.root)


def _listed(payload: dict) -> dict:
    """What the registration takes from the payload: a field it lists and the payload lacks fails the hook."""
    return {field: payload[field] for field in EVENTS[payload["hook_event_name"]].fields}


@pytest.fixture
async def codex_database(tmp_path: Path) -> Path:
    path = tmp_path / "seed.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repo.init_db()
    project = await repo.create_project("甲\u202e项目", root_path="/filled-in-by-the-side")
    await repo.create_task(None, "把每轮路径搬进服务", project_id=project.id)
    await repo.create_memory("global", "system", "完成\u200b即汇报", kind="directive")
    await repo.create_memory("project", project.id, "注释用英文", kind="constraint")
    await repo.create_channel_message(f"project:{project.id}", "cc-review", "请看\u202e第二轮意见",
                                      mentions=["leader-codex"], project_id=project.id)
    await close_db()
    return path


@pytest.fixture
def side(tmp_path: Path, codex_database: Path):
    started: list[CodexSide] = []

    def start(name: str) -> CodexSide:
        started.append(CodexSide(tmp_path / name, codex_database))
        return started[-1]

    yield start
    for one in started:
        one.stop()


def rows(one: CodexSide) -> dict[str, list[dict]]:
    """What the API stored, but for what it reads of the machine's usage on a clock of its own."""
    return {table: found for table, found in snapshot(one).items()
            if not table.startswith(("codex_usage_", "account_usage_"))}


# --------------------------------------------------------------------------- the recorded session


def _call(one: CodexSide, number: int, tool: str, arguments: dict, response: str, thread: str = ROOT_THREAD):
    named = {"tool_name": tool, "tool_input": arguments, "tool_use_id": f"exec-00000000-0000-4000-8000-{number:012d}"}
    yield one.event("PreToolUse", thread=thread, **named), thread
    yield one.event("PostToolUse", thread=thread, **named, tool_response=response), thread


def recorded(one: CodexSide) -> list[tuple[dict, str]]:
    """The session's events in order, and the thread that each call of the hook tool named."""
    wait, waited = _call(one, 5, "collaborationwait_agent", {"timeout_ms": 60000},
                         '{"message":"Wait completed.","timed_out":false}')
    refused, _ = _call(one, 2, "Bash", {"command": "echo probe-mcpdeny"}, "")
    child = {"agent_id": CHILD, "agent_type": "default"}
    return [
        (one.event("SessionStart", source="startup"), ROOT_THREAD),
        (one.event("UserPromptSubmit", prompt="请依次单独运行下面的命令：\n1. echo probe-hello"), ROOT_THREAD),
        *_call(one, 1, "Bash", {"command": "echo probe-hello"}, "probe-hello\n"),
        refused,
        *_call(one, 3, "update_plan", {"plan": []}, "Plan updated"),
        *_call(one, 4, "collaborationspawn_agent", {"task_name": "probe_sub", "message": "gAAAAAB" + "x" * 900},
               '{"task_name":"/root/probe_sub"}'),
        (one.event("SubagentStart", thread=CHILD, **child), CHILD),
        wait,
        *_call(one, 6, "Bash", {"command": "echo probe-sub"}, "probe-sub\n", CHILD),
        (one.event("SubagentStop", thread=CHILD, **child, agent_transcript_path=str(one.log(CHILD)),
                   stop_hook_active=False, last_assistant_message="`echo probe-sub` 执行一次"), CHILD),
        waited,
        *_call(one, 7, "Bash", {"command": "cat big.log"}, "x" * 60_000),
        (one.event("Stop", stop_hook_active=False, last_assistant_message="测试完成。"), ROOT_THREAD),
    ]


def test_both_ways_store_the_same_rows_and_say_the_same(side) -> None:
    before, now = side("old"), side("new")
    answers = []
    for one, deliver in ((before, before.by_codex_processes), (now, now.by_connection)):
        events = recorded(one)
        assert {payload["hook_event_name"] for payload, _thread in events} == set(REGISTERED)
        answers.append([deliver(payload, thread) for payload, thread in events])
        one.stop()
    for (payload, _thread), old, new in zip(events, *answers, strict=True):
        assert new == old, payload["hook_event_name"]
    said = {payload["hook_event_name"]: "\n".join(answer["user"] + answer["model"])
            for (payload, _thread), answer in zip(events, answers[1], strict=True)}
    assert "cc-review" in said["UserPromptSubmit"] and "- task_status: " in said["SubagentStart"]
    assert not said["PreToolUse"] + said["PostToolUse"] + said["SubagentStop"] + said["Stop"]
    old_rows, new_rows = rows(before), rows(now)
    assert set(new_rows) == set(old_rows) >= {"agents", "agent_activities", "events", "teams", "notice_deliveries"}
    for table in old_rows:
        assert new_rows[table] == old_rows[table], table
    assert {(row["name"], row["role"]) for row in new_rows["agents"]} == {
        ("Codex Leader", "leader"), ("Curie", "default")}
    # Six calls with something to record; the refused one has no end.
    assert [row["tool_name"] for row in new_rows["agent_activities"]].count("Bash") == 4
    assert kept_files(now) == kept_files(before)


# --------------------------------------------------------------------------- a session's turns


def turns(one: CodexSide, deliver) -> dict[str, dict]:
    """A session from a start that found no service on, and what each step said."""
    start = one.event("SessionStart", source="startup")
    said = {"start without the service": one.by_codex_processes(start, api_url=NO_SERVICE)}
    said["owed start"] = deliver(one.event("UserPromptSubmit", prompt="开工"))
    said["unread mention"] = deliver(one.event("UserPromptSubmit", prompt="继续"))
    for number in range(4):
        said[f"prompt {number}"] = deliver(one.event("UserPromptSubmit", prompt="再继续"))
    said["resumed"] = one.by_codex_processes(one.event("SessionStart", source="resume"), api_url=NO_SERVICE)
    said["prompt after resume"] = deliver(one.event("UserPromptSubmit", prompt="接着做"))
    elsewhere = one.root / "其他目录"
    elsewhere.mkdir()
    fresh = {"session_id": UNKNOWN, "cwd": str(elsewhere), "transcript_path": None}
    one.by_codex_processes({**start, **fresh}, api_url=NO_SERVICE)
    said["owed start in a folder that is no project"] = deliver(
        {**one.event("UserPromptSubmit", prompt="开工"), **fresh}, UNKNOWN)
    return said


def test_a_session_hears_the_same_from_the_service_as_from_its_own_processes(side) -> None:
    before, now = side("old"), side("new")
    old, new = turns(before, before.by_codex_processes), turns(now, now.by_connection)
    for one in (before, now):
        one.stop()
    for step in old:
        assert new[step] == old[step], step
    text = {step: "\n".join(answer["user"] + answer["model"]) for step, answer in new.items()}
    assert "Codex 适配已加载；OS API 可达" in text["owed start"] and "注释用英文" in text["owed start"]
    assert "cc-review" in text["unread mention"] and text["prompt 3"] == ""
    assert "Codex 适配已加载" in text["prompt after resume"]
    assert "即汇报" in text["owed start in a folder that is no project"]
    assert "注释用英文" not in text["owed start in a folder that is no project"]
    assert rows(now) == rows(before)
    assert kept_files(now) == kept_files(before)


# --------------------------------------------------------------------------- whose an event is


def test_a_review_is_its_sessions_and_an_unknown_thread_is_nobodys(side) -> None:
    one = side("only")
    one.by_connection(one.event("PreToolUse", tool_name="Bash", tool_use_id="exec-1", tool_input={"command": "ls"}))
    in_review = {"thread": REVIEW, "tool_name": "Bash", "tool_input": {"command": "git diff"}, "model": "codex-model-b"}
    one.by_connection(one.event("PreToolUse", tool_use_id="exec-2", **in_review), REVIEW)
    one.by_connection(one.event("PostToolUse", tool_use_id="exec-2", tool_response="", **in_review), REVIEW)
    nobodys = one.event("PreToolUse", tool_name="Bash", tool_use_id="exec-3", tool_input={"command": "ls"})
    assert one.by_connection(nobodys, UNKNOWN)["model"] == []
    [(name, model, log)] = one.rows("select name, model, transcript_path from agents")
    assert (name, model, log) == ("Codex Leader", "codex-model-a", str(one.log(ROOT_THREAD)))
    assert one.rows("select input_summary from agent_activities where input_summary like '%git diff%'")
    assert one.tool_calls() == 2
    assert _counts(one)["unplaced"] == 1
    # Its row is written a moment later: nothing of the miss is remembered.
    with closing(sqlite3.connect(one.codex / "state_5.sqlite")) as state, state:
        state.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)", (
            UNKNOWN, str(one.log(UNKNOWN)), _sent_out_by(CHILD), "Noether", "default", None, "", "0.179.0"))
    one.by_connection(one.event("SubagentStart", thread=CHILD, agent_id=CHILD, agent_type="default"), CHILD)
    one.by_connection(nobodys, UNKNOWN)
    assert {name for (name,) in one.rows("select name from agents")} == {"Codex Leader", "Curie", "Noether"}


def test_a_sub_agents_or_a_reviews_prompt_takes_nothing_from_its_session(side) -> None:
    one = side("only")
    prompt = one.event("UserPromptSubmit", prompt="看一遍")
    for thread in (CHILD, REVIEW, UNKNOWN, ""):
        assert one.by_connection(prompt, thread) == heard([], one.root)
    assert "cc-review" in "".join(one.by_connection(prompt)["model"])


LEFT_BEHIND = "send_event_codex.py"  # its entry stays where the user put a hook of theirs behind it in the same group


@pytest.mark.parametrize("command_first", [True, False], ids=["command-first", "call-first"])
def test_a_start_that_a_command_left_in_place_reports_too_is_one_agent(side, command_first) -> None:
    one = side("only")
    session = one.event("SessionStart", source="startup")
    for _twice in range(2):
        one.process(LEFT_BEHIND, "SessionStart", payload=session)
    child = one.event("SubagentStart", thread=CHILD, agent_id=CHILD, agent_type="default")
    reports = [lambda: one.process(LEFT_BEHIND, "SubagentStart", payload=child),
               lambda: one.by_connection(child, CHILD)]
    for report in reports if command_first else reversed(reports):
        report()
    assert sorted(one.rows("select name, role, session_id, status from agents")) == [
        ("Codex Leader", "leader", ROOT_THREAD, "busy"), ("Curie", "default", ROOT_THREAD, "busy")]
    one.by_connection(one.event("SubagentStop", thread=CHILD, agent_id=CHILD, agent_type="default",
                                agent_transcript_path=str(one.log(CHILD)), stop_hook_active=False,
                                last_assistant_message="完成"), CHILD)
    assert len(one.rows("select id from agents")) == 2


def _counts(one: CodexSide) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", one.api.port, timeout=30)
    connection.request("GET", "/api/hooks/ingest-stats")
    return json.loads(connection.getresponse().read())["window"]


# --------------------------------------------------------------------------- the connection


def test_a_folder_that_is_no_project_gets_no_error_and_other_tools_still_ask_for_one(side) -> None:
    one = side("only")
    elsewhere = one.root / "elsewhere"
    elsewhere.mkdir()
    one.wire = McpWire(one.api.port, {"X-AITeam-Project-Dir": str(elsewhere)})
    for payload, thread in recorded(one):
        one.by_connection({**payload, "cwd": str(elsewhere)}, thread)
    refused = one.wire.call("task_status", {"task_id": "x"})
    assert refused["isError"] and "not a registered project" in refused["content"][0]["text"]
    assert _counts(one)["failed"] == 0


def test_the_calls_of_a_sub_agent_codex_has_no_record_of_are_filled_in_when_it_ends(side) -> None:
    one = side("only")
    one.by_connection(one.event("PreToolUse", tool_name="Bash", tool_use_id="exec-1", tool_input={"command": "ls"}))
    child = Rollout(one.codex, ROOT_THREAD, ROOT_THREAD, str(one.project)).subagent(UNKNOWN)
    child.run(command("exec-2", "echo of the sub-agent"))
    ended = one.event("SubagentStop", thread=UNKNOWN, agent_id=UNKNOWN, agent_type="default", stop_hook_active=False,
                      agent_transcript_path=str(child.path), last_assistant_message="ok")
    one.by_connection(ended, UNKNOWN)
    one.wait_until(lambda: one.tool_calls() == 2, "the sub-agent's call was not filled in")


def test_calls_cut_off_by_a_killed_service_are_filled_in_once_it_is_back(side) -> None:
    """One call was running when the service was killed, one ran while it was gone; the session's file has both."""
    one = side("only")
    session = Rollout(one.codex, ROOT_THREAD, ROOT_THREAD, str(one.project)).begin()
    with closing(sqlite3.connect(one.codex / "state_5.sqlite")) as state, state:
        state.execute("UPDATE threads SET rollout_path = ? WHERE id = ?", (str(session.path), ROOT_THREAD))

    def deliver(event: str, call: CodexCall | None = None) -> None:
        said = {"stop_hook_active": False, "last_assistant_message": "ok"} if call is None else {
            "tool_name": call.tool, "tool_input": call.input, "tool_use_id": call.id, "tool_response": call.response}
        one.by_connection({**one.event(event, **said), "transcript_path": str(session.path)})

    whole, cut_off, unheard = (command(f"exec-{name}", f"echo {name}") for name in ("whole", "cut-off", "unheard"))
    deliver("PreToolUse", whole)
    session.run(whole)
    deliver("PostToolUse", whole)
    deliver("PreToolUse", cut_off)
    one.api.proc.kill()
    one.api.proc.wait(timeout=30)
    session.run(cut_off)
    session.run(unheard)

    def stored() -> list[tuple]:
        return one.rows("select input_summary, status from agent_activities order by input_summary")

    assert [status for _, status in stored()] == ["running", "completed"]
    one.restart()  # no event comes: the start alone fills them in
    one.wait_until(lambda: len(stored()) == 3 and {status for _, status in stored()} == {"completed"},
                   "the calls were not filled in")
    assert ["cut-off" in stored()[0][0], "unheard" in stored()[1][0], "whole" in stored()[2][0]] == [True] * 3
    before = stored()
    one.wire = None  # Codex connects anew
    deliver("Stop")
    one.restart()
    assert stored() == before


# The answer to a call is held until its client has closed the connection, and then written as ever.
ANSWERS_ONCE_THE_CLIENT_LEFT = """
import asyncio
from pathlib import Path
from aiteam.api import codex_turns

_when_out = codex_turns.when_out

async def _late(request, sent):
    Path("asked").touch()
    if Path("leaves").exists():
        while not await request.is_disconnected():
            await asyncio.sleep(0.01)
    await _when_out(request, sent)

codex_turns.when_out = _late
"""


def test_what_a_client_that_left_was_to_hear_is_said_again(side) -> None:
    one = side("only")
    one.restart(ANSWERS_ONCE_THE_CLIENT_LEFT)
    one.by_codex_processes(one.event("SessionStart", source="startup"), api_url=NO_SERVICE)
    prompt = one.event("UserPromptSubmit", prompt="开工")
    (one.root / "leaves").touch()
    wire = McpWire(one.api.port)
    leaving = wire.start(TOOL, _listed(prompt), {"threadId": ROOT_THREAD})
    one.wait_until((one.root / "asked").exists, "the prompt was not answered")
    leaving.close()
    records = one.root / "home" / ".aiteam" / "brief-state"
    one.wait_until(lambda: all(not json.loads(path.read_text(encoding="utf-8")).get("busy")
                               for path in records.glob("*.json")), "the delivery was not given up")
    (one.root / "leaves").unlink()
    again = "\n".join(one.by_connection(prompt)["model"])
    assert "注释用英文" in again
    assert "注释用英文" not in "\n".join(one.by_connection(prompt)["model"]), "said once"


RAISES = """
from aiteam.api import codex_turns

def _raise(*args, **kwargs):
    raise RuntimeError("broken on purpose")

codex_turns.normalize = codex_turns.wake_in = codex_turns.render_catalog = _raise
"""


def test_whatever_goes_wrong_the_answer_is_empty_and_no_error(side) -> None:
    one = side("only")
    one.restart(RAISES)
    events = [(payload, thread) for payload, thread in recorded(one)
              if payload["hook_event_name"] in EVENTS and payload.get("tool_name") != "update_plan"]
    for payload, thread in events:
        assert one.by_connection(payload, thread) == heard([], one.root)
    wire = one.wire
    for odd in ({}, {"hook_event_name": "Unheard"}, {"hook_event_name": 7}, {"hook_event_name": "Stop"}):
        said = wire.call(TOOL, odd)
        assert said["content"] == [{"type": "text", "text": ""}] and not said.get("isError")
    # A sub-agent's start fails twice, in its record and in its answer.
    assert _counts(one)["failed"] == len(events) + 1 + 4


def test_an_installer_can_ask_the_service_whether_it_answers_the_hook_tool(side) -> None:
    one = side("only")
    assert codex_hook_readiness.service(one.api.url, TOOL, hook_core.open_api) is None
    other = codex_hook_readiness.service(one.api.url, "os_hook_event_2", hook_core.open_api)
    assert other and other.reason == codex_hook_readiness.OLD_SERVICE


def test_the_hook_tool_is_on_no_list_and_unknown_to_a_process_of_its_own(side) -> None:
    one = side("only")
    listed = McpWire(one.api.port).request("tools/list", {})
    assert b"task_status" in listed and TOOL.encode() not in listed
    code = ("import asyncio\nfrom fastmcp import Client\nfrom aiteam.mcp.server import mcp\n"
            "async def main():\n async with Client(mcp) as client:\n"
            f"  said = await client.call_tool({TOOL!r}, {{}}, raise_on_error=False)\n"
            "  print(said.is_error, said.content[0].text)\nasyncio.run(main())")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                          env={**one.api.env, "AITEAM_API_URL": one.api.url}, cwd=one.root)
    assert done.stdout.startswith("True") and "Unknown tool" in done.stdout, done.stderr[-2000:]
