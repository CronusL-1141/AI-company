"""Reading tool calls out of a Claude Code transcript, from a position on."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

import pytest

import aiteam
from aiteam.clock import parse_utc
from aiteam.services.transcript_tool_calls import hook_payload, read
from aiteam.types import TranscriptPosition
from tests.cc_transcripts import Call, Transcript

SESSION = "11111111-2222-4333-8444-555555555555"
ANOTHER = "99999999-2222-4333-8444-555555555555"


@pytest.fixture()
def main(tmp_path) -> Transcript:
    return Transcript.main(tmp_path / "projects", SESSION)


START = TranscriptPosition()


def _read(transcript: Transcript, position: TranscriptPosition = START, *, since=None, limit: int = 1000):
    since = since or transcript.now - timedelta(days=1)
    return read(str(transcript.path), transcript.session_id, position, since=since, limit=limit)


def _started(batch) -> list[str]:
    return [call.tool_use_id for call in batch.starts]


def _ended(batch) -> list[str]:
    return [call.tool_use_id for call in batch.ends]


def test_a_call_is_read_with_what_its_row_needs(main):
    call = Call("toolu_1", "Read", {"file_path": "/work/a.py"}, {"type": "text", "file": {"n": 1}})
    started, ended = main.start(call), main.end(call)

    batch = _read(main)

    (start,), (end,) = batch.starts, batch.ends
    assert (start.tool_use_id, start.tool_name, start.input_summary) == ("toolu_1", "Read", "/work/a.py")
    assert (parse_utc(start.at), parse_utc(end.at)) == (started, ended)
    assert (end.output_summary, end.error) == ("{'type': 'text', 'file': {'n': 1}}", None)
    assert batch.cwd == "/work" and not batch.more


@pytest.mark.parametrize(("content", "error"), [
    ("Exit code 1\nboom", "Exit code 1 boom"),
    ([{"type": "text", "text": "no such"}, {"type": "text", "text": "file"}], "no such file"),
    ("", "failed"),
    ([{"type": "image"}], "failed"),
], ids=["text", "blocks", "empty", "no text"])
def test_a_failed_call_says_why(main, content, error):
    main.start(Call("toolu_1"))
    main.line("user", {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
                                    "content": content}]}, toolUseResult="Error: x")
    (end,) = _read(main).ends
    assert (end.error, end.output_summary) == (error, "")


def test_a_call_the_host_turned_down_never_ran(main):
    main.run(Call("toolu_1", text="<tool_use_error>File has not been read yet.</tool_use_error>", failed=True))
    main.run(Call("toolu_2", text="Exit code 1", failed=True))
    assert [end.ran for end in _read(main).ends] == [False, True]


@pytest.mark.parametrize("call", [
    Call("toolu_1", "SendMessage", {"to": "main", "message": "x" * 100_000}, {"success": True, "message": "sent"}),
    Call("toolu_1", "mcp__x__y", {}, [{"type": "text", "text": "blocks"}]),
    Call("toolu_1", failed=True, text="Exit code 1"),
], ids=["long", "blocks", "failed"])
@pytest.mark.parametrize("agent", [False, True], ids=["main session", "sub-agent"])
def test_what_the_host_posted_is_read_again_from_the_calls_lines(main, call, agent):
    transcript = main.subagent("a0", "builder") if agent else main
    transcript.start(Call("toolu_0"), call)
    transcript.end(Call("toolu_0"))
    transcript.end(call)
    batch = _read(transcript)
    start, end = batch.starts[1], batch.ends[1]
    assert len(json.dumps(asdict(batch))) < 2_000  # nothing whole is carried along
    with transcript.path.open("rb") as file:
        started, ended = (hook_payload(file, SESSION, which, lambda payload: True) for which in (start, end))
        assert hook_payload(file, SESSION, end, lambda payload: payload["tool_name"] == "Glob") is None
    its_own = {"transcript_path", "agent_id", "agent_type"}  # known from the file's place, not its lines
    posted = [{key: value for key, value in transcript.live(event, call).items() if key not in its_own}
              for event in ("PreToolUse", "PostToolUseFailure" if call.failed else "PostToolUse")]
    assert started == posted[0] and ended == posted[1] | {"duration_ms": 500}


def test_the_calls_without_a_result_yet_go_with_the_position(main):
    main.run(Call("toolu_0"))
    line = main.path.stat().st_size
    main.start(Call("toolu_1"))
    first = _read(main)
    assert first.position.open == {"toolu_1": line}
    main.run(Call("toolu_2"))
    second = _read(main, first.position)
    assert second.position.open == {"toolu_1": line}
    main.end(Call("toolu_1"))
    last = _read(main, second.position)
    assert [end.started for end in last.ends] == [line] and last.position.open == {}


def test_a_call_that_is_no_longer_where_it_was_is_not_taken_for_another(main):
    main.run(Call("toolu_1"))
    start = _read(main).starts[0]
    main.path.unlink()
    main.run(Call("toolu_2"))
    with main.path.open("rb") as file, pytest.raises(ValueError, match="no longer"):
        hook_payload(file, SESSION, start, lambda payload: True)


def test_calls_quoted_by_other_lines_are_not_calls(main):
    call = Call("toolu_1")
    main.line("api-request-blob", {"content": [{"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {}}]})
    main.line("user", {"content": 'text that says {"type":"tool_use","id":"toolu_8"}'})
    main.line("user", {"content": [{"type": "tool_use", "id": "toolu_7", "name": "Bash", "input": {}}]})
    main.write("{\"type\": \"assistant\", \"message\": {\"content\": [{\"type\": \"tool_use\"\n")  # cut by a crash
    main.write(json.dumps(["tool_use", '"tool_use"']) + "\n")
    main.start(Call("not an id: spaces"), call)
    batch = _read(main)
    assert _started(batch) == ["toolu_1"] and _ended(batch) == []


def test_reading_on_takes_only_what_was_added(main):
    main.run(Call("toolu_1"))
    first = _read(main)
    main.run(Call("toolu_2"))
    second = _read(main, first.position)
    assert (_started(second), _ended(second)) == (["toolu_2"], ["toolu_2"])
    assert _read(main, second.position).position == second.position
    assert second.position.offset == main.path.stat().st_size


def test_a_line_still_being_written_is_read_once_it_is_whole(main):
    main.run(Call("toolu_1"))
    whole = main.path.read_bytes()
    main.start(Call("toolu_2"))
    line = main.path.read_bytes()[len(whole):]
    for cut in (1, len(line) // 2, len(line) - 1):
        main.path.write_bytes(whole + line[:cut])
        batch = _read(main)
        assert _started(batch) == ["toolu_1"] and batch.position.offset == len(whole)
    main.path.write_bytes(whole + line)
    assert _started(_read(main, batch.position)) == ["toolu_2"]


def test_a_file_that_is_not_the_one_read_is_read_from_its_start(main):
    main.run(Call("toolu_1"))
    main.run(Call("toolu_2"))
    position = _read(main).position
    main.path.unlink()
    main.run(Call("toolu_3"))
    assert _started(_read(main, position)) == ["toolu_3"]  # shorter
    main.run(Call("toolu_4"))
    main.run(Call("toolu_5"))
    assert main.path.stat().st_size > position.offset
    assert _started(_read(main, position)) == ["toolu_3", "toolu_4", "toolu_5"]  # longer, other content


def test_a_long_read_stops_at_its_limit_and_goes_on_from_there(main):
    for n in range(5):
        main.run(Call(f"toolu_{n}"))
    position, seen, reads = TranscriptPosition(), [], 0
    while True:
        batch = _read(main, position, limit=4)
        seen += _started(batch)
        position, reads = batch.position, reads + 1
        if not batch.more:
            break
    assert seen == [f"toolu_{n}" for n in range(5)] and reads == 3


def test_what_was_written_before_the_cutoff_is_passed_over(main):
    main.run(Call("toolu_old"))
    straddling = Call("toolu_straddling")
    main.start(straddling)
    since = main.now
    main.end(straddling)
    main.run(Call("toolu_new"))
    batch = _read(main, since=since)
    assert _started(batch) == ["toolu_new"]
    assert _ended(batch) == ["toolu_straddling", "toolu_new"]  # may close a row that is still running
    assert [end.started is None for end in batch.ends] == [True, False]


@pytest.mark.parametrize("mark", [{"requestSessionId": ANOTHER}, {"forkedFrom": {"sessionId": ANOTHER}},
                                  {"sessionId": ANOTHER}], ids=["request session", "forked from", "session"])
def test_the_lines_a_forked_session_opens_with_are_the_other_sessions(main, mark):
    main.start(Call("toolu_copied"), **mark)
    main.end(Call("toolu_copied"))  # results carry no mark
    main.start(Call("toolu_own"), requestSessionId=SESSION)
    assert _started(_read(main)) == ["toolu_own"]


def test_a_forked_subagents_file_starts_after_the_call_that_launched_it(main):
    fork = main.subagent("f0", "fork", isFork=True, toolUseId="toolu_launch")
    fork.run(Call("toolu_parent"))
    fork.start(Call("toolu_launch", "Agent"))
    before = _read(fork)  # the copy is not complete yet: nothing is known to be the fork's own
    assert (before.starts, before.ends, before.position) == ([], [], TranscriptPosition())
    fork.end(Call("toolu_launch", "Agent"))
    fork.run(Call("toolu_own"))
    batch = _read(fork)
    assert (_started(batch), _ended(batch), batch.agent_type) == (["toolu_own"], ["toolu_own"], "fork")
    fork.run(Call("toolu_next"))
    assert _started(_read(fork, batch.position)) == ["toolu_next"]


def test_a_subagent_that_is_no_fork_is_read_whole(main):
    plain = main.subagent("a0", "builder", toolUseId="toolu_launch")
    plain.run(Call("toolu_1"))
    batch = _read(plain)
    assert (_started(batch), batch.agent_type) == (["toolu_1"], "builder")


def test_the_reader_starts_without_the_types_of_the_service():
    """A long read is a process of its own, and aiteam.types takes several times as long to import as the rest."""
    code = f"import sys, {read.__module__}; print('aiteam.types' in sys.modules, 'pydantic' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                          env={**os.environ, "PYTHONPATH": str(Path(aiteam.__file__).parents[1])})
    assert done.stdout.split() == ["False", "False"]
