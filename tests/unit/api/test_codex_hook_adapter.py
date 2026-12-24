"""Codex's payload as the event the translator takes, and an answer as the output Codex reads."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from aiteam.api import codex_turns
from aiteam.api.codex_hook_adapter import _WITHOUT_ITS_LINE, Origin, ignored, normalize, render, wake_in
from aiteam.api.codex_threads import Thread
from aiteam.api.turns.facts import Answer, Refused
from aiteam.api.wake_push import template
from aiteam.hooks import user_notice
from aiteam.hooks.agent_watermark import Said
from aiteam.mcp.codex_hooks import EVENTS
from aiteam.services.tool_call_records import SENT_ONCE

SCHEMA = json.loads((Path(__file__).parents[1] / "hooks" / "codex_hook_output.schema.json").read_text())
SESSION, CHILD, TURN, WAKE = (f"01a2a000-0000-7000-8000-{digit * 12}" for digit in "1234")
AT = "2026-12-21T20:56:16+00:00"
ROOT = Thread(SESSION, SESSION, None, "cli", "Codex Leader", "", "/logs/root.jsonl", "0.180.0")
SENT_OUT = Thread(CHILD, SESSION, SESSION, "subagent", "Curie", "worker", "/logs/child.jsonl", "0.180.0")
LINE = f"{user_notice.PREFIX} 有一条提示"


def _payload(event: str = "PostToolUse", **fields) -> dict:
    return {"hook_event_name": event, "session_id": SESSION, "turn_id": TURN, "cwd": "/w", "model": "current",
            "transcript_path": "/logs/said.jsonl", "tool_name": "Bash", "tool_use_id": "exec-1",
            "tool_input": {"command": "ls"}, "tool_response": "out", **fields}


def _origin(thread: Thread | None, helper: bool = False) -> Origin:
    return Origin(thread, helper, "/home/.codex", 42)


def test_a_sub_agents_call_is_its_own_under_its_session() -> None:
    event = normalize(_payload(), _origin(SENT_OUT), AT)
    assert {key: event[key] for key in ("session_id", "agent_id", "parent_thread_id", "transcript_path")} == {
        "session_id": SESSION, "agent_id": CHILD, "parent_thread_id": SESSION, "transcript_path": "/logs/child.jsonl"}
    assert event["codex_observation"] == {
        "version": 1, "actor_id": CHILD, "root_session_id": SESSION, "parent_thread_id": SESSION,
        "source_kind": "subagent", "agent_name": "Curie", "agent_role": "worker", "model": "current",
        "transcript_path": "/logs/child.jsonl", "cli_version": "0.180.0"}
    assert (event["harness"], event["codex_home_dir"], event["codex_parent_pid"]) == ("codex", "/home/.codex", 42)
    assert event["source_observed_at"] == event["_codex_completion_observed_at"] == AT
    assert "_codex_completion_observed_at" not in normalize(_payload("PreToolUse"), _origin(SENT_OUT), AT)


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_an_event_says_that_nobody_sends_it_again(event) -> None:
    assert normalize(_payload(event), _origin(ROOT), AT)[SENT_ONCE] is True


def test_a_reviews_model_and_log_are_not_its_sessions() -> None:
    unlogged = ROOT._replace(transcript="")
    helped = normalize(_payload(), _origin(unlogged, helper=True), AT)
    assert (helped["agent_id"], helped["codex_observation"]["model"], helped["transcript_path"]) == ("", "", "")
    own = normalize(_payload(), _origin(unlogged), AT)
    assert (own["codex_observation"]["model"], own["transcript_path"]) == ("current", "/logs/said.jsonl")


def test_a_session_set_back_to_an_earlier_turn_is_read_on_in_the_file_it_writes_now() -> None:
    """Its thread stays the one known, whose file was looked up before; a sub-agent's end names its session's file."""
    assert normalize(_payload("Stop"), _origin(ROOT), AT)["transcript_path"] == "/logs/said.jsonl"
    assert normalize(_payload("SubagentStop"), _origin(SENT_OUT), AT)["transcript_path"] == "/logs/child.jsonl"


def test_a_session_nothing_is_known_of_yet_still_reports_what_the_payload_says() -> None:
    event = normalize(_payload(), _origin(None), AT)
    assert "codex_observation" not in event and event["transcript_path"] == "/logs/said.jsonl"


def test_what_is_too_large_goes_and_whose_it_is_stays() -> None:
    long_home = "/home/" + "h" * 300
    command = {"command": "c" * 60_000}
    event = normalize(_payload(tool_response={"parts": ["r" * 40_000]}, tool_input=command),
                      _origin(SENT_OUT)._replace(home=long_home), AT)
    assert "tool_response" not in event and event["_stripped"] is True and event["tool_input"] == command
    for field in ("codex_observation", "agent_id", "turn_id", "tool_use_id", "_codex_completion_observed_at",
                  SENT_ONCE):
        assert event[field] == normalize(_payload(), _origin(SENT_OUT), AT)[field], field
    assert event["codex_home_dir"] == long_home


@pytest.mark.parametrize(("tool", "dropped"), [
    ("update_plan", True), ("mcp__codex_app__open", True), ("Bash", False), ("mcp__ai_team_os__task_status", False),
    ("update_plans", False),
])
def test_the_hosts_own_bookkeeping_is_ignored(tool, dropped) -> None:
    assert ignored(_payload(tool_name=tool)) is dropped


@pytest.mark.parametrize("language", template.LANGUAGES)
def test_a_wake_message_is_known_by_its_whole_shape(language) -> None:
    pointer = template._codex_pointer("team:a", WAKE, "codex-a", SESSION, language)
    for prompt in (pointer, template.orca_pointer(WAKE)):
        found = wake_in(_payload("UserPromptSubmit", prompt=prompt))
        assert found.id == WAKE and len(found.proof) == 64
        assert found.proof != wake_in(_payload("UserPromptSubmit", prompt=prompt, turn_id=CHILD)).proof
    for typed in (f"看看 {pointer}", f"{pointer}\n顺便改一下", pointer.replace(WAKE, "x" * 36), "开工", ""):
        assert wake_in(_payload("UserPromptSubmit", prompt=typed)) is None
    assert wake_in(_payload("UserPromptSubmit", prompt=pointer, turn_id=None)) is None


def _said(event: str, answer: Answer) -> dict:
    document = json.loads(render(event, answer))
    jsonschema.validate(document, SCHEMA)
    assert document.get("hookSpecificOutput", {}).get("hookEventName", event) == event
    return document


def test_the_user_gets_one_line_and_the_model_hears_which_it_may_not_have_been() -> None:
    header = user_notice.MODEL_HEADER[("zh", True)].split("{line}")[0]
    answer = Answer(Said((f"\x1b[33m{LINE}\x1b[0m",), (f"{header}{LINE}", "记忆\n")))
    assert _said("UserPromptSubmit", answer) == {"systemMessage": LINE, "hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": f"{header}{LINE}\n记忆"}}
    for lines in ((LINE, f"{LINE}二"), ("没有前缀的一行",)):
        said = _said("UserPromptSubmit", Answer(Said(lines, (f"{header}{LINE}",))))
        assert "可能没有显示" in said["hookSpecificOutput"]["additionalContext"]
        assert said.get("systemMessage") == (LINE if LINE in lines else None)


def test_nothing_to_say_is_no_text_and_a_finished_wake_ends_its_turn() -> None:
    assert render("PostToolUse", Answer()) == ""
    assert _said("UserPromptSubmit", Answer(stop=True)) == {"continue": False}


def test_a_lone_surrogate_does_not_break_the_answer() -> None:
    said = _said("UserPromptSubmit", Answer(Said((), ("a\udc80b",))))
    assert said["hookSpecificOutput"]["additionalContext"] == "a\ufffdb"


@pytest.mark.parametrize("breaks", ["\n", ""], ids=["lines", "one-long-line"])
def test_what_codex_would_put_in_a_file_is_cut_off_the_longest_part(breaks) -> None:
    memories = breaks.join(["记忆" * 20] * 300)
    text = _said("UserPromptSubmit", Answer(Said((), ("开头", memories, "未读提示"))))
    text = text["hookSpecificOutput"]["additionalContext"]
    assert 9_000 < len(text.encode()) <= 10_000
    assert text.startswith("开头\n记忆") and text.endswith("\n未读提示")
    assert "memory_list" in text.split("\n")[-2]
    cut = int(text.split("后面 ")[1].split(" 字")[0])
    assert cut == len(memories) - sum(len(line) for line in text.split("\n")[1:-2]) - (
        text.count("\n") - 3) * len(breaks)


@pytest.mark.parametrize("line, reason", [
    pytest.param(LINE, LINE, id="plain"), pytest.param(f"\x1b[31m{LINE}\x1b[0m", LINE, id="coloured"),
    pytest.param("", _WITHOUT_ITS_LINE, id="none"), pytest.param("没有前缀的一行", _WITHOUT_ITS_LINE, id="not-ours"),
])
def test_a_refusal_always_has_a_reason(line, reason) -> None:
    """Codex runs the command when it is empty, and drops the whole answer over a field it does not know."""
    assert json.loads(render("PreToolUse", Answer(refused=Refused(line, "为什么")))) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        "additionalContext": "为什么"}}


def test_an_explanation_codex_would_put_in_a_file_is_cut_with_no_word_of_the_memories() -> None:
    said = json.loads(render("PreToolUse", Answer(refused=Refused(LINE, "路径\n" * 3_000))))
    text = said["hookSpecificOutput"]["additionalContext"]
    assert 9_000 < len(text.encode()) <= 10_000 and text.endswith(" 字未显示）") and "memory_list" not in text


def test_every_event_is_answered_before_its_host_gives_up() -> None:
    assert all(codex_turns._MARGIN_S < event.timeout_s for event in EVENTS.values())
    assert codex_turns._RECORD_WAIT_S < EVENTS["PreToolUse"].timeout_s
