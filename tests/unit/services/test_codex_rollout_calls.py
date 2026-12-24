"""Reading tool calls out of a Codex session file, from a position on."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import aiteam
from aiteam.clock import parse_utc
from aiteam.services.codex_rollout_calls import hook_payload, read, read_head, thread_of
from aiteam.types import TranscriptPosition
from tests.codex_rollouts import (
    CHILD,
    OTHER_ROOT,
    REVIEW,
    ROOT,
    TURN,
    Rollout,
    command,
    function,
    image,
    mcp,
    patched,
    search,
    sleep,
    spawn,
)

START = TranscriptPosition()


@pytest.fixture()
def main(tmp_path) -> Rollout:
    return Rollout(tmp_path)


def _read(rollout: Rollout, position: TranscriptPosition = START, *, since=None, limit: int = 1000):
    since = since or rollout.now - timedelta(days=1)
    return read(str(rollout.path), rollout.thread_id, position, since=since, limit=limit)


def _taken(rollout: Rollout) -> list[str]:
    batch = _read(rollout)
    assert {call.tool_use_id for call in batch.ends} <= {call.tool_use_id for call in batch.starts}
    return [call.tool_use_id for call in batch.starts]


NEVER_RAN = "Failed to create unified exec process: No such file or directory (os error 2)"
ITEMS = {
    "command": (command(output="done\n"), "Bash", "ls", "done", None),
    "command that failed": (command(output="boom\n", code=2), "Bash", "ls", "boom", None),
    "command that never ran": (command(output=NEVER_RAN, code=-1), "Bash", "ls", "", NEVER_RAN),
    "command turned down": (command(output="").but(status="declined", exit_code=None), "Bash", "ls", "", "failed"),
    "command without a shell": (command(output="").but(command=["git", "log", "a b"]), "Bash", "git log 'a b'",
                                "", None),
    "patch": (patched(), "apply_patch", "*** Begin Patch *** Add File: /work/notes/a.md",
              "Success. Updated the following files: A a.md", None),
    "patch that failed": (patched().but(status="failed", stdout="", stderr="no such context\n"), "apply_patch",
                          "*** Begin Patch *** Add File: /work/notes/a.md", "", "no such context"),
    "MCP call": (mcp(), "mcp__ai_team_os__task_status", "{'task_id': 't-1'}",
                 "{'content': [{'type': 'text', 'text': '{\"success\": true}'}], 'isError': False}", None),
    "MCP call that failed": (
        mcp().but(status="failed", result={"content": [{"type": "text", "text": "not a project"}], "isError": True}),
        "mcp__ai_team_os__task_status", "{'task_id': 't-1'}", "", "not a project"),
    "MCP call that got no answer": (
        mcp().but(status="failed", result=None, error={"message": "timed out awaiting tools/call after 120s"}),
        "mcp__ai_team_os__task_status", "{'task_id': 't-1'}", "", "timed out awaiting tools/call after 120s"),
    "image": (image(), "view_image", "{'path': '/work/图 1.png'}", "{}", None),
    "sleep": (sleep(), "clocksleep", "{'duration_ms': 60000}", "", None),
    "search": (search(), "webrun", "{'query': 'x'}", "", None),
}


@pytest.mark.parametrize(("call", "tool", "said", "output", "error"), ITEMS.values(), ids=ITEMS)
def test_an_item_that_is_done_is_the_whole_call(main, call, tool, said, output, error):
    ended = main.item(call.item, took=timedelta(seconds=3))

    batch = _read(main)

    (start,), (end,) = batch.starts, batch.ends
    assert (start.tool_use_id, start.tool_name, start.input_summary, start.turn_id) == (call.id, tool, said, TURN)
    assert (end.tool_use_id, end.output_summary, end.error) == (call.id, output, error)
    assert (parse_utc(start.at), parse_utc(end.at)) == (ended - timedelta(seconds=3), ended)
    assert start.line == end.line == end.started and batch.position.open == {}
    assert (batch.cwd, batch.agent_type, batch.more) == ("/work", "", False)


def test_a_function_call_ends_with_its_output_line_in_a_later_read_too(main):
    call = spawn()
    started = main.start(call)
    first = _read(main)
    main.run(command())
    second = _read(main, first.position)
    ended = main.end(call)
    last = _read(main, second.position)

    (start,), (end,) = first.starts, last.ends
    assert (start.tool_name, start.turn_id, parse_utc(start.at)) == ("collaborationspawn_agent", TURN, started)
    assert first.position.open == second.position.open == {call.id: start.line}
    assert (end.started, end.output_summary, parse_utc(end.at)) == (start.line, "{\"task_name\":\"/root/sql\"}".replace(
        "\":\"", "\": \""), ended)
    assert last.position.open == {}


FUNCTIONS = {
    ("collaboration", "send_message"): "collaborationsend_message",
    (None, "list_agent_models"): "list_agent_models",
    ("functions", "request_user_input_async"): "request_user_input_async",
    ("multi_agent_v1", "wait_agent"): "multi_agent_v1wait_agent",
    ("a_new_namespace", "a_new_tool"): "a_new_namespacea_new_tool",
    # These have an item that says more.
    (None, "exec_command"): None, ("functions", "apply_patch"): None, (None, "view_image"): None,
    ("clock", "sleep"): None, ("web", "run"): None, ("mcp__ai_team_os", "task_status"): None,
    # No hook runs for these, or the hook script passes nothing on.
    (None, "wait"): None, (None, "write_stdin"): None, (None, "update_plan"): None,
}


@pytest.mark.parametrize(("named", "tool"), FUNCTIONS.items(), ids=[name for _, name in FUNCTIONS])
def test_a_function_is_named_as_its_hook_events_name_it_or_not_taken(main, named, tool):
    main.run(function("call_1", named[1], named[0]))
    batch = _read(main)
    assert [call.tool_name for call in batch.starts] == ([tool] if tool else [])
    assert len(batch.ends) == len(batch.starts) and batch.position.open == {}


@pytest.mark.parametrize(("server", "tool", "name"), [
    ("ai-team-os", "task_status", "mcp__ai_team_os__task_status"),
    ("codex_apps", "github.fetch_file", "mcp__codex_apps__github__fetch_file"),
    ("codex_app", "anything", None),
], ids=["dash", "dot", "passed over by the hook script"])
def test_an_mcp_tool_is_named_as_its_hook_events_name_it(main, server, tool, name):
    main.run(mcp(server=server, tool=tool))
    assert [call.tool_name for call in _read(main).starts] == ([name] if name else [])


@pytest.mark.parametrize(("call", "name"), [
    (function(name="update_plan", namespace=None), "update_plan"),
    (mcp(server="codex_app", tool="anything"), "mcp__codex_app__anything"),
    (mcp(), "mcp__ai_team_os__task_status"),
    (spawn(), "collaborationspawn_agent"),
], ids=["plan", "app", "OS tool", "spawn"])
def test_what_is_passed_over_is_what_the_hook_script_passes_on_nothing_of(main, monkeypatch, call, name):
    """The script is frozen and has a list of its own (_is_inert)."""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "plugin" / "harness" / "codex" / "hooks"))
    with patch.dict(sys.modules):  # what the script imports has names of other hosts' scripts
        script = importlib.import_module("send_event_codex")
    main.run(call)
    assert script._is_inert("PreToolUse", {"tool_name": name}) == (_read(main).starts == [])


def test_a_command_still_running_is_not_ended_by_what_it_gave_back_so_far(main):
    """Asked for as a function, a command has an output line as soon as it gives back control, and its
    item once it is done."""
    call = command("call_1", "make")
    asked = function("call_1", "exec_command", None, {"cmd": "make"}, "Process running with session ID 7")
    main.run(asked)
    early = _read(main)
    main.run(call)
    late = _read(main, early.position)
    assert (early.starts, early.ends) == ([], [])
    assert [(end.tool_use_id, end.output_summary) for end in late.ends] == [("call_1", "a.txt b.txt")]


def test_an_output_that_names_no_call_is_passed_over(main):
    main.start(function())
    main._line("response_item", {"type": "function_call_output", "id": "fco_1", "output": "delivered"})
    batch = _read(main)
    assert (len(batch.starts), batch.ends, list(batch.position.open)) == (1, [], ["call_7"])


def test_items_that_are_no_tool_call_are_passed_over(main):
    for item in ({"type": "Reasoning", "id": "rs_1", "summary_text": [], "raw_content": []},
                 {"type": "AgentMessage", "id": "msg_1", "content": [{"type": "Text", "text": "\"item_completed\""}]},
                 {"type": "SubAgentActivity", "id": "call_8", "kind": "started", "agent_thread_id": CHILD},
                 {"type": "CollabAgentToolCall", "id": "call_9", "tool": "wait", "status": "completed"},
                 {"type": "Extension", "id": "exec-1", "kind": "a.new_kind"}):
        main.item(item)
    assert _taken(main) == []


def test_the_lines_a_forked_subagent_copied_from_its_parent_are_not_its_calls(main):
    fork = main.subagent(head={"subagent_history_start_ordinal": 5, "forked_from_id": ROOT})
    fork.begin()
    fork._line("session_meta", {"id": ROOT, "session_id": ROOT, "source": "cli"})
    fork.item(command("exec-parents").item, thread_id=ROOT)
    fork.run(spawn("call_parents"))
    assert fork.ordinal == 5
    mine = fork.run(command("exec-own"))
    assert _taken(fork) == [mine.id]


def test_a_review_mirrored_in_the_file_that_asked_for_it_is_not_that_ones(main):
    main.run(command("exec-own"))
    main.item(command("exec-reviews").item, thread_id=REVIEW)
    review = main.review()
    review.head = {"subagent_history_start_ordinal": 9}  # as written there too, though all lines are its own
    review.run(command("exec-reviews"))
    assert (_taken(main), _taken(review)) == (["exec-own"], ["exec-reviews"])


def test_a_line_half_written_is_left_for_the_next_read(main):
    main.run(command("exec-1"))
    whole = main.path.stat().st_size
    main.item(command("exec-2").item)
    text = main.path.read_text(encoding="utf-8")
    main.path.write_text(text[:whole + 300], encoding="utf-8")
    first = _read(main)
    assert (first.position.offset, len(first.ends)) == (whole, 1)
    main.write(text[whole + 300:])
    second = _read(main, first.position)
    assert [end.tool_use_id for end in second.ends] == ["exec-2"]
    again = _read(main, second.position)
    assert (again.starts, again.ends, again.position) == ([], [], second.position)


def test_what_ended_before_the_time_asked_for_is_passed_over(main):
    main.run(command("exec-1"))
    since = main.now
    main.item(command("exec-2").item, took=timedelta(hours=1))  # was running then
    assert [end.tool_use_id for end in _read(main, since=since).ends] == ["exec-2"]


CALLS = [command(output="x" * 9000), patched(), mcp(), image(), function(), spawn()]


@pytest.mark.parametrize("call", CALLS, ids=[call.tool for call in CALLS])
def test_what_the_hook_script_posted_is_read_again_from_the_calls_lines(main, call):
    main.run(command("exec-0"), call)
    batch = _read(main)
    assert len(json.dumps(asdict(batch))) < 3_000  # nothing whole is carried along
    whose = {"cwd", "transcript_path", "agent_id", "agent_name", "codex_observation", "turn_id",
             "_codex_completion_observed_at"}  # not the line's to say, or not needed again
    posted = [{key: value for key, value in main.live(event, call).items() if key not in whose}
              for event in ("PreToolUse", "PostToolUse")]
    if call.tool == "apply_patch":  # the item has the changes, not the patch's own words
        for payload in posted:
            payload["tool_input"] = {"command": "*** Begin Patch\n*** Add File: /work/notes/a.md"}
    with main.path.open("rb") as file:
        read_again = [hook_payload(file, ROOT, which, lambda payload: True)
                      for which in (batch.starts[1], batch.ends[1])]
        assert hook_payload(file, ROOT, batch.ends[1], lambda payload: payload["tool_name"] == "Glob") is None
    assert read_again == posted


def test_no_event_told_of_the_end_of_a_failed_call(main):
    main.item(mcp().but(status="failed", result=None, error={"message": "timed out"}).item)
    batch = _read(main)
    with main.path.open("rb") as file:
        assert hook_payload(file, ROOT, batch.starts[0], lambda payload: True)["hook_event_name"] == "PreToolUse"
        assert hook_payload(file, ROOT, batch.ends[0], lambda payload: True) is None


NAMES = {
    f"rollout-2026-12-23T08-55-39-{ROOT}.jsonl": ROOT,
    f"rollout-2026-12-23T08-55-39-{ROOT}_{OTHER_ROOT}.jsonl": ROOT,  # set back to an earlier turn
    f"rollout-2026-12-23T08-55-39-{ROOT}.jsonl.zst": None,
    f"rollout-{ROOT}.jsonl": None,
    f"{ROOT}.jsonl": None,
    "": None,
}


@pytest.mark.parametrize(("name", "thread"), NAMES.items(), ids=[
    "plain", "set back", "compressed", "undated", "Claude Code's", "empty"])
def test_a_file_name_tells_the_thread(name, thread):
    assert thread_of(f"/home/x/.codex/archived_sessions/{name}") == thread


def test_the_first_line_tells_whose_calls_they_are(main):
    child = main.subagent().begin()
    review = main.review().begin()
    unnamed = main.subagent(OTHER_ROOT, name="").begin()
    heads = [read_head(str(rollout.path), rollout.thread_id) for rollout in (main.begin(), child, review, unnamed)]
    assert [(head.session_id, head.agent_name, head.agent_role, head.source) for head in heads[:3]] == [
        (ROOT, "", "", "cli"), (ROOT, "Ada the 2nd", "explorer", ""), (ROOT, "", "", "")]
    assert heads[3] is None
    assert read_head(str(child.path), ROOT) is None  # the name and the line must agree


@pytest.mark.parametrize("text", ["", "{\"type\": \"session_meta\", \"payl", "[]\n", "{\"payload\": {\"id\": 1}}\n"],
                         ids=["empty", "half", "no object", "no session"])
def test_a_file_without_its_first_line_yet_is_not_read(main, text):
    main.write(text)
    assert read_head(str(main.path), ROOT) is None
    batch = _read(main)
    assert (batch.position, batch.starts, batch.ends) == (START, [], [])


def test_a_child_process_answers_a_read(main):
    main.run(command("exec-1"), spawn())
    request = {"path": str(main.path), "id": ROOT, "position": asdict(START),
               "since": (main.now - timedelta(days=1)).isoformat(), "limit": 1000}
    answered = subprocess.run(
        [sys.executable, "-c", "from aiteam.services import codex_rollout_calls as reader; reader.child_main()"],
        input=json.dumps(request), capture_output=True, text=True, check=True,
        cwd=Path(aiteam.__file__).parents[1])
    assert json.loads(answered.stdout) == asdict(_read(main))
