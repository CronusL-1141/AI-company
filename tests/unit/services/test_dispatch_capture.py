"""Dispatch records from completed tool calls (aiteam.services.dispatch_capture).

Payloads are the hosts' receipt shapes after the hook's own trimming; the end-to-end
path through the API and the database is tests/unit/api/test_execution_lanes_e2e.py.
"""

from __future__ import annotations

from datetime import timedelta

from aiteam.clock import utc_now
from aiteam.ids import cc_tool_activity_id
from aiteam.services.dispatch_capture import dispatch_id, dispatch_records
from aiteam.types import DispatchKind, DispatchSource, HarnessId

from .._dispatch_receipts import (
    HANDBACK_DELIVERED,
    agent_completed,
    agent_input,
    agent_launched,
    codex_spawn_completion,
    hook_payload,
    message_queued,
    message_resumed,
)

SESSION = "11111111-2222-4333-8444-555555555555"
NOW = utc_now()


def _post(tool_name: str, tool_input: dict, response, **extra) -> dict:
    return hook_payload({"hook_event_name": "PostToolUse", "session_id": SESSION, "tool_name": tool_name,
                         "tool_input": tool_input, "tool_response": response, "tool_use_id": "toolu_01abc",
                         **extra})


def _records(payload: dict, caller: str | None = "leader-row", activity: str | None = "activity-row"):
    return dispatch_records(payload, caller_agent_id=caller, activity_id=activity, at=NOW)


def test_background_dispatch_names_the_child_and_keeps_heads():
    prompt = "派工正文 " * 200
    (record,) = _records(_post("Agent", agent_input("执行泳道施工", prompt),
                               agent_launched("a208b79a42931317c", "执行泳道施工", prompt)))
    assert record.kind is DispatchKind.DISPATCH and record.source is DispatchSource.HOOK
    assert record.subject_host_id == "a208b79a42931317c"
    assert (record.title, record.agent_type, record.model) == ("执行泳道施工", "os-builder", "model-alpha")
    assert record.caller_agent_id == "leader-row" and record.harness is HarnessId.CLAUDE_CODE
    assert len(record.body_head) == 500 and record.body_head.startswith("派工正文")
    assert record.call_id == "toolu_01abc" and record.occurred_at == NOW


def test_foreground_dispatch_is_both_dispatch_and_handback():
    payload = _post("Agent", agent_input("核对文档", "读两份文件"),
                    agent_completed("a0cc0de93f9fcce81", "读两份文件", "两处锚点缺失"), duration_ms=4200)
    dispatch, handback = _records(payload)
    assert (dispatch.kind, handback.kind) == (DispatchKind.DISPATCH, DispatchKind.HANDBACK)
    assert dispatch.occurred_at == NOW - timedelta(milliseconds=4200) and handback.occurred_at == NOW
    assert dispatch.subject_host_id == handback.subject_host_id == "a0cc0de93f9fcce81"
    assert handback.body_head == "两处锚点缺失" and dispatch.id != handback.id


def test_stripped_payload_still_records_the_dispatch_without_a_subject():
    # An oversized prompt makes the hook drop everything but the essential fields:
    # tool_input survives, the receipt (and the child's id) does not.
    payload = _post("Agent", agent_input("大派工", "长" * 40_000), agent_launched("a333", "大派工", "长"))
    assert payload.get("_stripped") is True and "tool_response" not in payload
    (record,) = _records(payload)
    assert record.subject_host_id is None and record.title == "大派工"


def test_only_a_resuming_message_is_a_wake():
    (wake,) = _records(_post("SendMessage", {"to": "a111", "summary": "返工", "message": "再改一处"},
                             message_resumed("a111aaaaaaaaaaaaa")))
    assert (wake.kind, wake.subject_host_id, wake.title, wake.body_head) == (
        DispatchKind.WAKE, "a111aaaaaaaaaaaaa", "返工", "再改一处")
    assert _records(_post("SendMessage", {"to": "a111", "message": "补充"}, message_queued("a111"))) == []


def test_handback_marks_the_subagent_itself():
    payload = _post("SubagentHandback", {"message": "交卷正文"}, HANDBACK_DELIVERED,
                    agent_id="a111aaaaaaaaaaaaa", agent_type="os-builder")
    (record,) = _records(payload, caller="child-row")
    assert (record.kind, record.subject_host_id, record.caller_agent_id, record.body_head) == (
        DispatchKind.HANDBACK, "a111aaaaaaaaaaaaa", "child-row", "交卷正文")
    refused = _post("SubagentHandback", {"message": "x"}, {"success": False}, agent_id="a111aaaaaaaaaaaaa")
    assert _records(refused) == []


def test_codex_spawn_has_no_subject_and_takes_the_task_name():
    payload = codex_spawn_completion()
    payload = {**payload, "harness": "codex", "tool_input": {**payload["tool_input"], "task_name": "reviewer",
                                                              "agent_type": "explorer"}}
    (record,) = _records(payload)
    assert record.harness is HarnessId.CODEX and record.subject_host_id is None
    assert (record.title, record.agent_type, record.call_id) == ("reviewer", "explorer", payload["tool_use_id"])
    # The task name falls back to the receipt's path when the input does not carry it.
    bare = {**payload, "tool_input": {}}
    assert _records(bare)[0].title == "agent-03"


def test_other_tools_and_failed_receipts_record_nothing():
    assert _records(_post("Bash", {"command": "ls"}, {"stdout": ""})) == []
    assert _records(_post("Agent", agent_input("x", "y"), {"status": "error", "error": "denied"})) == []


def test_ids_follow_the_activity_row_so_redelivery_and_backfill_coincide():
    payload = _post("Agent", agent_input("a", "b"), agent_launched("a1", "a", "b"))
    activity = cc_tool_activity_id(SESSION, "toolu_01abc")
    first = _records(payload, activity=activity)[0]
    later = dispatch_records(payload, caller_agent_id="leader-row", activity_id=activity, at=NOW + timedelta(hours=1))
    assert first.id == later[0].id == dispatch_id(SESSION, DispatchKind.DISPATCH, activity)
    # Without an activity row the subject and the instant key it.
    assert _records(payload, activity=None)[0].id != first.id
