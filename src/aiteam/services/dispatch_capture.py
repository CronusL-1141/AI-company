"""Dispatch records from a completed tool call: who was sent off, woken, or handed back.

The hook passes every PostToolUse here (aiteam.api.hook_translator); a tool call
that is none of the three yields nothing. Read from the structured receipt the host
returns, never from the activity row's 500-character text, whose field order and
cut-off are no contract (docs/subagent-execution-lanes-design.md §6.7).

Receipt shapes, as the hosts send them:

* Claude Code ``Agent``: ``tool_response`` is a dict. A background dispatch says
  ``status: async_launched`` with ``agentId``, ``description``, ``resolvedModel``
  and ``prompt``; a team member says ``teammate_spawned``; a foreground dispatch
  returns when the agent is done, ``status: completed`` with its ``content``, so
  that one call is both the dispatch and the handback.
* Claude Code ``SendMessage``: a message that resumed an idle agent carries
  ``resumedAgentId``. Any other message (to a running agent, to another session)
  wakes nobody and yields nothing.
* Claude Code ``SubagentHandback``: called by the subagent itself; the payload's
  ``agent_id`` is its own host id, ``tool_input.message`` its report.
* Codex ``spawn_agent`` (payload face ``collaborationspawn_agent``): the receipt is
  ``{"task_name": "/root/<name>"}`` and names no agent id, so the record has no
  subject and the read side pairs it with a child by time.

The hook trims each string of ``tool_response`` to 500 characters and, for a payload
over its size limit, drops everything but the essential fields (``tool_input``
stays). A dispatch whose receipt was dropped is still recorded, without a subject.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from aiteam.ids import content_id
from aiteam.types import (
    DISPATCH_BODY_CHARS,
    DISPATCH_TITLE_CHARS,
    AgentDispatch,
    DispatchKind,
    DispatchSource,
    HarnessId,
)

DISPATCH_TABLE = "agent_dispatches"
CC_DISPATCH_TOOL = "Agent"
CC_WAKE_TOOL = "SendMessage"
CC_HANDBACK_TOOL = "SubagentHandback"
# Codex payload faces of spawn_agent (plugin/harness/codex/surface.py TOOL_NAME_REGISTRY).
CODEX_DISPATCH_TOOLS = frozenset({"collaborationspawn_agent", "spawn_agent"})
DISPATCH_TOOLS = frozenset({CC_DISPATCH_TOOL, CC_WAKE_TOOL, CC_HANDBACK_TOOL, *CODEX_DISPATCH_TOOLS})
# Receipt statuses of a dispatch that is still running, and of one that has returned.
_LAUNCHED = frozenset({"async_launched", "teammate_spawned"})
_COMPLETED = "completed"
# The longest tool duration taken as real when placing a foreground dispatch's start.
_MAX_DURATION_MS = 7 * 24 * 3600 * 1000


def dispatch_id(session_id: str, kind: DispatchKind, activity_id: str | None, *,
                subject_host_id: str | None = None, occurred_at: datetime | None = None) -> str:
    """The record's id: the same for a redelivered event and for the backfill of its activity.

    Keyed by the agent_activities row of the tool call (aiteam.ids.cc_tool_activity_id,
    codex_tool_activity_id), which the hook derives from the host's call id and the
    backfill reads off the row, so the two never write the same call twice. Without
    one (no call id in the payload) the subject and the instant stand in.
    """
    if activity_id:
        return content_id(DISPATCH_TABLE, session_id, kind.value, activity_id)
    instant = occurred_at.isoformat() if occurred_at else ""
    return content_id(DISPATCH_TABLE, session_id, kind.value, "", subject_host_id or "", instant)


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return value.strip()[:limit]


def _first_text(content: Any) -> str:
    """The text of a foreground agent's returned content (a list of blocks, or a string)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                return block["text"]
    return ""


def _host_id(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() and len(value) <= 100 else None


def _duration_ms(payload: dict) -> int:
    value = payload.get("duration_ms")
    return value if type(value) is int and 0 <= value <= _MAX_DURATION_MS else 0


def _record(payload: dict, kind: DispatchKind, at: datetime, *, activity_id: str | None,
            caller_agent_id: str | None, subject_host_id: str | None, title: Any = "",
            agent_type: Any = "", model: Any = "", body: Any = "",
            source: DispatchSource = DispatchSource.HOOK) -> AgentDispatch:
    session_id = str(payload.get("session_id") or "")
    if payload.get("harness") == HarnessId.CODEX:
        harness = HarnessId.CODEX
        call_id = _host_id(payload.get("tool_call_id") or payload.get("tool_use_id"))
    else:
        harness = HarnessId.CLAUDE_CODE
        call_id = _host_id(payload.get("tool_use_id"))
    return AgentDispatch(
        id=dispatch_id(session_id, kind, activity_id, subject_host_id=subject_host_id, occurred_at=at),
        session_id=session_id, kind=kind, call_id=call_id, caller_agent_id=caller_agent_id,
        subject_host_id=subject_host_id, harness=harness,
        title=_text(title, DISPATCH_TITLE_CHARS), agent_type=_text(agent_type, 100),
        model=_text(model, 100), body_head=_text(body, DISPATCH_BODY_CHARS),
        occurred_at=at, source=source,
    )


def _cc_dispatch(payload: dict, tool_input: dict, response: dict, at: datetime,
                 common: dict[str, Any]) -> list[AgentDispatch]:
    status = response.get("status")
    common = {
        **common, "subject_host_id": _host_id(response.get("agentId") or response.get("agent_id")),
        "title": tool_input.get("description") or response.get("description") or tool_input.get("name"),
        "agent_type": tool_input.get("subagent_type") or "",
        "model": response.get("resolvedModel") or tool_input.get("model") or "",
    }
    prompt = tool_input.get("prompt") or response.get("prompt")
    if status == _COMPLETED:
        # A foreground dispatch: this completion is also its handback.
        started = at - timedelta(milliseconds=_duration_ms(payload))
        return [
            _record(payload, DispatchKind.DISPATCH, started, body=prompt, **common),
            _record(payload, DispatchKind.HANDBACK, at, body=_first_text(response.get("content")), **common),
        ]
    if response and status not in _LAUNCHED:
        return []  # a receipt that says the dispatch did not happen
    return [_record(payload, DispatchKind.DISPATCH, at, body=prompt, **common)]


def dispatch_records(payload: dict, *, caller_agent_id: str | None, activity_id: str | None, at: datetime,
                     source: DispatchSource = DispatchSource.HOOK) -> list[AgentDispatch]:
    """The records one completed tool call makes; empty for any other tool call.

    ``activity_id`` is the agent_activities row the hook keeps for this call (None
    when the call has no id to key it by); ``at`` is when the call completed; ``source``
    is who read it.
    """
    tool_name = payload.get("tool_name")
    if tool_name not in DISPATCH_TOOLS or not payload.get("session_id"):
        return []
    common: dict[str, Any] = {"activity_id": activity_id, "caller_agent_id": caller_agent_id, "source": source}
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    response = payload.get("tool_response")
    if payload.get("harness") == HarnessId.CODEX:
        if tool_name not in CODEX_DISPATCH_TOOLS:
            return []
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except ValueError:
                response = {}
        response = response if isinstance(response, dict) else {}
        title = tool_input.get("task_name") or str(response.get("task_name") or "").rsplit("/", 1)[-1]
        return [_record(payload, DispatchKind.DISPATCH, at, **common, subject_host_id=None, title=title,
                        agent_type=tool_input.get("agent_type") or "", model=tool_input.get("model") or "")]
    response = response if isinstance(response, dict) else {}
    if tool_name == CC_DISPATCH_TOOL:
        return _cc_dispatch(payload, tool_input, response, at, common)
    if tool_name == CC_WAKE_TOOL:
        woken = _host_id(response.get("resumedAgentId"))
        if woken is None:
            return []
        return [_record(payload, DispatchKind.WAKE, at, **common, subject_host_id=woken,
                        title=tool_input.get("summary"), body=tool_input.get("message"))]
    if tool_name == CC_HANDBACK_TOOL:
        own = _host_id(payload.get("agent_id"))
        if own is None or response.get("success") is False:
            return []
        return [_record(payload, DispatchKind.HANDBACK, at, **common, subject_host_id=own,
                        body=tool_input.get("message"))]
    return []
