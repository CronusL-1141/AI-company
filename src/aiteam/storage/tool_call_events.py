"""Tool calls as events, read from the activity table.

A tool call is one agent_activities row: when it started, and once it ended how long
it took and whether it failed. Its events (cc.tool_use, then cc.tool_complete or
cc.tool_failed) are not stored a second time in the events table; they are pushed
live as the row is written (aiteam.api.hook_translator) and listed from the row
(``list_tool_call_events``). The row's ``tool_events`` says which of its events are
read from it and keeps what they carry beyond the row (the agent as the host named
it, a Codex call's id, a redelivery's marker), so a pushed event and the listed one
have the same type, time and data. A phase is marked once. An event of a phase not
there is in the events table: every tool event was stored there before, and an older
version (on another machine, or after a rollback) still stores one per handling.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, literal, or_, select

from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentActivityModel
from aiteam.storage.repository import project_sessions
from aiteam.types import AgentActivity, Event, EventType

TOOL_CALL_EVENT_TYPES = frozenset({
    EventType.CC_TOOL_USE.value, EventType.CC_TOOL_COMPLETE.value, EventType.CC_TOOL_FAILED.value,
})
_ENDED = {"completed": EventType.CC_TOOL_COMPLETE.value, "error": EventType.CC_TOOL_FAILED.value}
_SESSION_SOURCE = "session:"
# How long before the oldest call listed a call may have started and still end
# among the events listed. A call that ran longer has its end left out of a list
# that does not reach back to its start; the host's own limit on a tool call is
# shorter than this.
_LONGEST_CALL = timedelta(hours=24)


def events_of(activity: AgentActivity, phases: Mapping[str, Mapping]) -> list[Event]:
    """The events of one tool call read from its row (``phases``, its ``tool_events``):
    its end once it has ended, then its start."""
    ended = end_event(activity, phases["end"]) if "end" in phases else None
    started = start_event(activity, phases["start"]) if "start" in phases else None
    return [event for event in (ended, started) if event is not None]


def start_event(activity: AgentActivity, extras: Mapping) -> Event:
    """The cc.tool_use event of a tool call, at its start; ``extras`` is the data it
    carries beyond the row, the agent's name among it when the host gave one."""
    return Event(
        id=f"{activity.id}:start", origin_node=activity.origin_node, type=EventType.CC_TOOL_USE,
        source=_source(activity), timestamp=activity.timestamp,
        data={**_common(activity), "tool_input_summary": activity.input_summary[:200], **extras},
    )


def end_event(activity: AgentActivity, extras: Mapping) -> Event | None:
    """The cc.tool_complete or cc.tool_failed event of a tool call that has ended, else None."""
    ended_type = _ENDED.get(activity.status)
    if ended_type is None:
        return None
    data = _common(activity)
    if ended_type == EventType.CC_TOOL_FAILED.value:
        error = activity.error or ""
        data |= {"error": error[:200], "interrupted": error.startswith("interrupted")}
    return Event(
        id=f"{activity.id}:end", origin_node=activity.origin_node, type=ended_type,
        source=_source(activity), timestamp=ended_at(activity), data={**data, **extras},
    )


def _source(activity: AgentActivity) -> str:
    return f"{_SESSION_SOURCE}{activity.session_id}"


def _common(activity: AgentActivity) -> dict[str, Any]:
    return {"tool_name": activity.tool_name, "session_id": activity.session_id, "agent_name": ""}


def ended_at(activity: AgentActivity) -> datetime:
    """When a finished call ended: when it was seen to end (a Codex call), else its
    start plus its duration."""
    if activity.ended_at is not None:
        return activity.ended_at
    return activity.timestamp + timedelta(milliseconds=activity.duration_ms or 0)


def wanted_types(event_type: str | None, type_prefix: str | None) -> frozenset[str]:
    """The tool call event types a type filter of the event list asks for."""
    if event_type is not None:
        return TOOL_CALL_EVENT_TYPES & {event_type}
    if type_prefix:
        # The event list's prefix match is ASCII case-insensitive (SQL LIKE).
        return frozenset(t for t in TOOL_CALL_EVENT_TYPES if t.lower().startswith(type_prefix.lower()))
    return TOOL_CALL_EVENT_TYPES


async def list_tool_call_events(
    db_url: str,
    *,
    types: Collection[str],
    limit: int,
    source: str | None = None,
    project_id: str | None = None,
    origins: Collection[str] | None = None,
) -> list[Event]:
    """The newest ``limit`` tool call events of these types, newest first.

    ``source`` is an event source (``session:<id>``); ``project_id`` keeps the calls
    of sessions that belong to the project (repository.project_sessions); ``origins``
    the calls written on these nodes.
    """
    types = TOOL_CALL_EVENT_TYPES & set(types)
    if not types or (source is not None and not source.startswith(_SESSION_SOURCE)):
        return []
    conditions: list[Any] = [AgentActivityModel.tool_events.is_not(None)]
    if source is not None:
        conditions.append(AgentActivityModel.session_id == source.removeprefix(_SESSION_SOURCE))
    if project_id is not None:
        conditions.append(AgentActivityModel.session_id.in_(project_sessions(project_id)))
    if origins is not None:
        conditions.append(AgentActivityModel.origin_node.in_(tuple(origins)))
    ended = [status for status, event_type in _ENDED.items() if event_type in types]
    # Only calls with an event wanted, before the limit is taken: a call whose only event
    # read from its row is not wanted would take the place of one that has.
    with_wanted = [and_(_phase_kept("end"), AgentActivityModel.status.in_(ended))] if ended else []
    if EventType.CC_TOOL_USE.value in types:
        with_wanted.append(_phase_kept("start"))
    conditions.append(or_(*with_wanted))
    statement = select(AgentActivityModel)
    async with get_session(db_url) as session:
        newest = (await session.scalars(
            statement.where(*conditions).order_by(AgentActivityModel.timestamp.desc()).limit(limit)
        )).all()
        running_late: list[Any] = []
        if ended and len(newest) == limit:
            # Every call read has an event at or after the oldest start. A call that
            # started earlier is among the newest events only by an end after it.
            oldest = newest[-1].timestamp
            running_late = (await session.scalars(statement.where(
                *conditions, AgentActivityModel.status.in_(ended), _phase_kept("end"),
                AgentActivityModel.timestamp < oldest, AgentActivityModel.timestamp >= oldest - _LONGEST_CALL,
                _ends_at_or_after(oldest),
            ))).all()
    return newest_first(_project(newest + running_late, types), limit)


def _phase_kept(phase: str) -> Any:
    """SQL for a call whose ``phase`` event is read from its row."""
    return func.json_extract(AgentActivityModel.tool_events, f"$.{phase}").is_not(None)


def _ends_at_or_after(moment: datetime) -> Any:
    """SQL for ``ended_at(activity) >= moment``."""
    start = func.julianday(AgentActivityModel.timestamp)
    duration_days = func.coalesce(AgentActivityModel.duration_ms, 0) / 86_400_000.0
    end = func.coalesce(func.julianday(AgentActivityModel.ended_at), start + duration_days)
    return end >= func.julianday(literal(moment, AgentActivityModel.timestamp.type))


def _project(rows: Iterable[AgentActivityModel], types: Collection[str]) -> Iterable[Event]:
    for model in rows:
        for event in events_of(model.to_pydantic(), model.tool_events or {}):
            if event.type in types:
                yield event


def newest_first(events: Iterable[Event], limit: int) -> list[Event]:
    """Events newest first, cut to ``limit``; an end listed before its own start at the same time."""
    return sorted(events, key=lambda event: (event.timestamp, event.id.endswith(":end")), reverse=True)[:limit]
