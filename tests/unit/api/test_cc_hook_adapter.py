"""Claude Code's raw payload to the event the translator takes, and OS's words to Claude Code's output.

That both ways of delivering an event store the same rows is
tests/integration/test_cc_hook_entries.py; here is what that comparison cannot show.
"""

from __future__ import annotations

import json

import pytest

from aiteam.api import cc_config_scope, cc_hook_adapter
from aiteam.api.turns.facts import Answer, Said
from aiteam.hooks import hook_core, send_event


def test_both_entries_drop_the_same_tools():
    assert cc_hook_adapter.IGNORED_TOOLS == send_event._INERT_TOOLS
    assert cc_hook_adapter.TOOL_EVENTS == send_event._TOOL_EVENTS


@pytest.mark.parametrize("filler", ["x" * (3 * 1024 * 1024), {"rows": ["y" * 300] * 9_000}], ids=["text", "rows"])
def test_an_event_of_megabytes_keeps_what_pairs_and_places_it(filler):
    payload = {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_use_id": "toolu_1", "tool_name": "Write",
               "cwd": "/w", "agent_id": "a1", "duration_ms": 7,
               "tool_input": {"file_path": "/w/a.py", "content": filler}, "tool_response": {"stdout": filler}}
    event = cc_hook_adapter.normalize(payload)
    assert len(json.dumps(event)) <= hook_core.MAX_BODY_BYTES
    assert event["tool_input"]["file_path"] == "/w/a.py"
    kept = ("hook_event_name", "session_id", "tool_use_id", "tool_name", "cwd", "agent_id", "duration_ms")
    assert {key: event[key] for key in kept} == {key: payload[key] for key in kept}
    assert len(json.dumps(payload["tool_response"])) > hook_core.MAX_BODY_BYTES, "the caller's payload is left whole"


def test_the_team_comes_from_the_sessions_own_config_folder(tmp_path):
    for folder, team in (("other", "not-this-one"), ("mine", "crew")):
        config = tmp_path / folder / "teams" / "t1" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"name": team, "leadSessionId": "s1"}), encoding="utf-8")
    broken = tmp_path / "mine" / "teams" / "a-broken" / "config.json"
    broken.parent.mkdir()
    broken.write_text("{", encoding="utf-8")
    payload = {"hook_event_name": "SubagentStart", "session_id": "s1", "agent_id": "a1"}
    with cc_config_scope.bound(tmp_path / "mine"):
        assert cc_hook_adapter.normalize(payload)["cc_team_name"] == "crew"
        assert "cc_team_name" not in cc_hook_adapter.normalize({**payload, "session_id": "s2"})
        assert "cc_team_name" not in cc_hook_adapter.normalize({**payload, "hook_event_name": "Stop"})


def test_the_answer_is_claude_codes_hook_output():
    assert cc_hook_adapter.render("Stop", Answer()) == {}
    line = "[AI Team OS] 子 agent 交付"
    said = Said(user=(line, "no prefix"), model=("one", "two \ud800"))
    assert cc_hook_adapter.render("PostToolUse", Answer(said)) == {
        "systemMessage": line,
        "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "one\ntwo �"},
    }
    assert cc_hook_adapter.render("PermissionDenied", Answer(retry=False)) == {
        "hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": False}}


@pytest.mark.parametrize("event", ["PreCompact", "PostCompact"])
def test_a_compaction_event_gets_no_output_at_all(event):
    """Claude Code puts whatever comes back at these two into the compaction or on the screen, {} too."""
    assert cc_hook_adapter.render(event, Answer(Said(user=("[AI Team OS] x",)))) is None
    assert cc_hook_adapter.HookResponse(None, event, Answer()).body == b""


def test_context_past_the_hosts_limit_is_cut_at_a_line_and_says_so():
    """Past it Claude Code keeps the text in a file and gives the model a preview and the path."""
    lines = tuple(f"{number}: " + "字" * 400 for number in range(40))
    context = cc_hook_adapter.render("UserPromptSubmit", Answer(Said(model=lines)))["hookSpecificOutput"][
        "additionalContext"]
    assert len(context) <= cc_hook_adapter._MAX_CONTEXT_CHARS
    *kept, note = context.split("\n")
    assert tuple(kept) == lines[:len(kept)] and len(kept) > 20
    assert "超出长度上限" in note
