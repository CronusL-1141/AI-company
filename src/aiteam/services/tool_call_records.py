"""What a tool call leaves in the database beside its activity row, and which calls do.

Most calls leave their agent_activities row and nothing else. The rest is named here and
nowhere else, for the two that act on it:

* the live path (HookTranslator._record_beside), as the call's hook events arrive;
* the reconciler (aiteam.api.tool_call_reconcile), which reads the whole input and response
  of these calls only out of the transcript, and has what a lost event would have left
  recorded by the same method of the translator.

Kinds of record: an event of the call's own (``call_event``), dispatch records
(services.dispatch_capture), a workflow run, a channel identity declaration, a Codex
launch. A new kind of event is one entry of ``_EVENTS``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

from sqlalchemy.exc import OperationalError

from aiteam.services.codex_exec_launch_parser import cc_bash_launches
from aiteam.services.dispatch_capture import DISPATCH_TOOLS
from aiteam.services.tool_call_text import normalize_tool_name
from aiteam.types import EventType, HarnessId

logger = logging.getLogger(__name__)

CallPhase = Literal["start", "end", "failure"]
# The moments of a call, by the hook event the host reports each with.
PHASES: dict[str, CallPhase] = {"PreToolUse": "start", "PostToolUse": "end", "PostToolUseFailure": "failure"}

CHANNEL_IDENTITY_TOOL = "channel_identity"
WORKFLOW_TOOL = "Workflow"

# Tools the OS records nothing of, not even a row. The forwarding hook script has the same
# list and drops their events before sending them; it is frozen, so it cannot import this one.
IGNORED_TOOLS = frozenset({
    "TodoWrite",  # local checklist bookkeeping
    "ToolSearch",  # deferred tool schema lookup
    "BashOutput",  # polling a background shell started by an earlier Bash
    "KillShell",
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
})

# Set on the payload of a Codex event nobody sends again: one Codex handed the service itself, or one
# that never came and was read from a transcript instead.
SENT_ONCE = "_sent_once"

# A message between agents can be thousands of characters; what is cut is still counted (message_chars).
_MESSAGE_CHARS = 4000


@contextmanager
def beside(what: str, payload: Mapping[str, Any]) -> Iterator[None]:
    """Record something beside a tool call's activity row: failing at it costs the call neither its
    row nor its other records.

    Not so when the database would not take it (locked too long, disk full): the event then
    goes unrecorded as a whole, and is made up for from the transcript its call is in, or was
    read back from. A Codex event its hook script sent is recorded all the same: the script
    sends the completion again.
    """
    try:
        yield
    except Exception as error:  # noqa: BLE001 - see above
        if isinstance(error, OperationalError) and (
                payload.get("harness") != HarnessId.CODEX or SENT_ONCE in payload):
            raise
        logger.warning("%s of a %s call not recorded", what, payload.get("tool_name"), exc_info=True)


def leaves_records(payload: Mapping[str, Any]) -> bool:
    """Whether this tool event is of a call that leaves something beside its activity row."""
    name = _name(payload)
    return name in _RECORDED_TOOLS or bool(cc_bash_launches(payload))


def call_event(phase: CallPhase, payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The type and data of the event this moment of the call is, None for any other."""
    told_at, event_type, build = _EVENTS.get(_name(payload), (None, "", None))
    tool_input = payload.get("tool_input") or {}
    if told_at != phase or not isinstance(tool_input, dict):
        return None
    data = build(payload, tool_input)
    return None if data is None else (event_type, {"session_id": payload.get("session_id", ""), **data})


def _name(payload: Mapping[str, Any]) -> str:
    name = payload.get("tool_name")
    return normalize_tool_name(name) if isinstance(name, str) else ""


def _agent(payload: Mapping[str, Any]) -> str:
    return payload.get("agent_type", "")


def _task_stopped(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any]:
    """The host has no event for an aborted task or sub-agent: the call that stops one is the only sign of it."""
    return {
        "cc_task_id": str(tool_input.get("task_id") or ""),
        "reason": str(tool_input.get("reason") or ""),
        "agent_name": _agent(payload),
    }


def _meeting_started(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any]:
    return {
        "agent_name": _agent(payload),
        "topic": tool_input.get("topic", ""),
        "participants": tool_input.get("participants", []),
        "rationale": tool_input.get("purpose", "")[:200],
        "alternatives": [],
        "outcome": "pending",
    }


def _task_assigned(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any]:
    return {
        "agent_name": _agent(payload),
        "task_title": tool_input.get("title", tool_input.get("task", "")),
        "assigned_to": tool_input.get("agent_name", tool_input.get("assigned_to", "")),
        "rationale": tool_input.get("description", "")[:200],
        "alternatives": [],
        "outcome": "pending",
    }


def _plan_presented(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any] | None:
    """The whole plan put to the user; the row keeps 200 characters of it."""
    plan = str(tool_input.get("plan") or "")
    return {"agent_name": _agent(payload), "plan": plan, "plan_chars": len(plan)} if plan else None


def _message_sent(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any]:
    """A private message between the host's agents: a read-only mirror. It never goes to
    channel_messages, the OS's own broadcast channel, which means something else."""
    body = tool_input.get("message")
    body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {
        "sender": _agent(payload),
        "recipient": str(tool_input.get("to") or ""),
        "summary": str(tool_input.get("summary") or "")[:200],
        "message": body[:_MESSAGE_CHARS],
        "message_chars": len(body),
    }


def _user_asked(payload: Mapping[str, Any], tool_input: dict) -> dict[str, Any]:
    """What the user was asked and what they chose: the later work rests on it.

    The host sends a list, ``questions``; the single ``question`` is an older shape.
    """
    questions = [item for item in tool_input.get("questions") or [] if isinstance(item, dict)]
    asked = [str(item.get("question") or "") for item in questions]
    if questions:
        options = [option for item in questions if isinstance(item.get("options"), list) for option in item["options"]]
    else:
        asked = [str(tool_input["question"])] if tool_input.get("question") else []
        options = tool_input.get("options") or []
    response = payload.get("tool_response", {})
    return {
        "agent_name": _agent(payload),
        "question": "\n".join(text for text in asked if text),
        "question_count": len(asked),
        "headers": [str(item["header"]) for item in questions if item.get("header")],
        "options": options,
        "answer": response if isinstance(response, (str, dict, list)) else "",
    }


_Build = Callable[[Mapping[str, Any], dict], dict[str, Any] | None]
_EVENTS: dict[str, tuple[CallPhase, str, _Build]] = {
    "TaskStop": ("start", EventType.CC_TASK_STOPPED.value, _task_stopped),
    "meeting_create": ("start", EventType.DECISION_MEETING_STARTED.value, _meeting_started),
    "task_run": ("start", EventType.DECISION_TASK_ASSIGNED.value, _task_assigned),
    "ExitPlanMode": ("end", EventType.DECISION_PLAN_PRESENTED.value, _plan_presented),
    "AskUserQuestion": ("end", EventType.DECISION_USER_ASKED.value, _user_asked),
    "SendMessage": ("end", EventType.CC_MESSAGE_SENT.value, _message_sent),
}
_RECORDED_TOOLS = frozenset({*_EVENTS, *DISPATCH_TOOLS, WORKFLOW_TOOL, CHANNEL_IDENTITY_TOOL})
