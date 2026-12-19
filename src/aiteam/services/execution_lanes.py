"""Execution lanes: who worked when in a session, and what each agent was sent to do.

The read model behind the session lane page and the history rows of a project
(docs/subagent-execution-lanes-design.md §6). Read-only: no write path, no timer.
The counting is SQL (aiteam.storage.lane_queries), bounded by a session or a set
of agents before time; what is left here is putting the counts together, over at
most a few hundred agents and records.

States, titles and parents are derived when read, from facts only:

* a lane's state follows LaneState (§6.1); a quiet busy agent is "no activity for
  N minutes", never "stuck";
* a subagent's title and parent come from its dispatch record (agent_dispatches),
  joined on the host's agent id; a dispatch whose receipt named no agent (every
  Codex spawn, a stripped payload) is paired with the child born closest after it,
  and the lane says so (LaneTitleSource.DISPATCH_TIME_PAIRED);
* a session's last activity is read off its members, never written back (§6.7).
"""

from __future__ import annotations

import base64
import bisect
import json
import logging
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aiteam.api import session_titles
from aiteam.clock import from_timestamp, parse_utc, utc_now
from aiteam.services.usage_coverage import classify_unattributed
from aiteam.storage import lane_queries
from aiteam.storage.agent_dispatches import AgentDispatchRepository
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    LANE_DEFAULT_WINDOW_SECONDS,
    LANE_IDLE_AFTER_SECONDS,
    LANE_MAX_BUCKETS,
    SESSION_STRIP_BUCKETS,
    Agent,
    AgentDispatch,
    AgentStatus,
    DispatchKind,
    ExecutionLanes,
    HarnessId,
    Lane,
    LaneDetail,
    LaneKind,
    LaneMarker,
    LaneMarkerKind,
    LaneNote,
    LaneSegment,
    LaneSession,
    LaneState,
    LaneTitleSource,
    LaneTotals,
    LaneUsage,
    LaneWindow,
    LaneWorkflowRun,
    LiveAgent,
    OverviewHelper,
    SessionRun,
    SessionRunKind,
    SessionRunsPage,
    SessionRunSummary,
    Team,
    WorkflowRun,
)

logger = logging.getLogger(__name__)

# Bucket lengths a window may use: the shortest that keeps it within LANE_MAX_BUCKETS.
_BUCKET_STEPS = (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800)
# A child born within this long after a dispatch that named no agent may be that dispatch's
# (a receipt can also arrive a moment after the child's start).
_PAIR_AFTER = timedelta(seconds=60)
_PAIR_BEFORE = timedelta(seconds=10)
# A busy agent still counts as handed back when it was last seen this soon after its handback
# (the host reports the agent's stop a little later).
_HANDBACK_GRACE = timedelta(seconds=120)
_LIVE_STATES = frozenset({LaneState.RUNNING, LaneState.IDLE})
# A session's subagents that no longer work, listed beside their count (the latest this many).
FINISHED_LISTED = 6


class CursorError(ValueError):
    """A page cursor this service did not issue."""


def encode_cursor(at: datetime, key: str) -> str:
    raw = json.dumps([at.isoformat(), key], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        at, key = json.loads(raw)
        return parse_utc(at), str(key)
    except (ValueError, TypeError) as exc:
        raise CursorError("invalid cursor") from exc


# ── Window ───────────────────────────────────────────────────────────────────


def bucket_seconds_for(span_seconds: float) -> int:
    """The shortest bucket step that draws the span in at most LANE_MAX_BUCKETS buckets."""
    target = max(1.0, span_seconds / LANE_MAX_BUCKETS)
    for step in _BUCKET_STEPS:
        if step >= target:
            return step
    return math.ceil(target / 86400) * 86400


def aligned_window(start: datetime, end: datetime, *, span_all: bool = False) -> LaneWindow:
    """The window from start to end on whole buckets: starts on a bucket boundary, at most 96 buckets."""
    if end <= start:
        end = start + timedelta(seconds=60)
    step = bucket_seconds_for((end - start).total_seconds())
    while True:
        first = math.floor(start.timestamp() / step) * step
        count = math.ceil((end.timestamp() - first) / step)
        if count <= LANE_MAX_BUCKETS:
            break
        step = bucket_seconds_for(step * (LANE_MAX_BUCKETS + 1))
    aligned = from_timestamp(first)
    return LaneWindow(start=aligned, end=aligned + timedelta(seconds=step * count), bucket_seconds=step,
                      bucket_count=count, span_all=span_all)


def _last_seen(agent: Agent) -> datetime:
    return agent.last_active_at or agent.created_at


def _measured(agent: Agent) -> bool:
    """Whether the agent's usage was measured (an unmeasured one is never read as zero)."""
    return agent.tokens_measured_at is not None and agent.output_tokens is not None


def default_window(agents: Sequence[Agent], now: datetime) -> LaneWindow:
    """The six hours that end at the session's last activity (or now, while a lane runs)."""
    end = max(_last_seen(a) for a in agents)
    if any(a.status == AgentStatus.BUSY for a in agents):
        end = max(end, now)
    return aligned_window(end - timedelta(seconds=LANE_DEFAULT_WINDOW_SECONDS), end)


def lifetime_window(agents: Sequence[Agent], now: datetime) -> LaneWindow:
    """From the first agent's start to the last activity (or now, while a lane runs)."""
    start = min(a.created_at for a in agents)
    end = max(_last_seen(a) for a in agents)
    if any(a.status == AgentStatus.BUSY for a in agents):
        end = max(end, now)
    return aligned_window(start, end, span_all=True)


# ── Records: pairing, marks, state ───────────────────────────────────────────


@dataclass
class _Marks:
    """One lane's records: its dispatch (and how it was matched), wakes, handbacks."""

    dispatch: AgentDispatch | None = None
    paired_by_time: bool = False
    wakes: list[AgentDispatch] = field(default_factory=list)
    handbacks: list[AgentDispatch] = field(default_factory=list)


def _lane_kind(agent: Agent) -> LaneKind:
    return LaneKind.LEADER if agent.role == lane_queries.LEADER_ROLE else LaneKind.SUBAGENT


def assign_records(agents: Sequence[Agent], records: Iterable[AgentDispatch]) -> dict[str, _Marks]:
    """Each subagent's dispatch, wakes and handbacks, by agent id.

    A record names its agent by the host's id. A dispatch that names none, or names
    an agent this session does not have, is given to the child born closest after
    it (same host), once.
    """
    by_host = {a.cc_tool_use_id: a for a in agents if a.cc_tool_use_id and _lane_kind(a) is LaneKind.SUBAGENT}
    marks: dict[str, _Marks] = defaultdict(_Marks)
    loose: list[AgentDispatch] = []
    for record in records:
        owner = by_host.get(record.subject_host_id or "")
        if owner is None:
            if record.kind is DispatchKind.DISPATCH:
                loose.append(record)
            continue
        lane = marks[owner.id]
        if record.kind is DispatchKind.DISPATCH:
            lane.dispatch = lane.dispatch or record
        elif record.kind is DispatchKind.WAKE:
            lane.wakes.append(record)
        else:
            lane.handbacks.append(record)
    _pair_by_time(agents, loose, marks)
    return marks


def _pair_by_time(agents: Sequence[Agent], loose: list[AgentDispatch], marks: dict[str, _Marks]) -> None:
    loose.sort(key=lambda r: r.occurred_at)
    times = [r.occurred_at for r in loose]
    used: set[int] = set()
    orphans = sorted((a for a in agents if _lane_kind(a) is LaneKind.SUBAGENT and marks[a.id].dispatch is None),
                     key=lambda a: a.created_at)
    for child in orphans:
        low = bisect.bisect_left(times, child.created_at - _PAIR_AFTER)
        high = bisect.bisect_right(times, child.created_at + _PAIR_BEFORE)
        candidates = [i for i in range(low, high) if i not in used
                      and (loose[i].harness is None or child.harness is None or loose[i].harness == child.harness)]
        if not candidates:
            continue
        best = min(candidates, key=lambda i: abs((child.created_at - times[i]).total_seconds()))
        used.add(best)
        marks[child.id].dispatch = loose[best]
        marks[child.id].paired_by_time = True


def lane_state(agent: Agent, marks: _Marks | None, now: datetime) -> tuple[LaneState, int | None]:
    """The lane's state and, when it is quiet, for how long in milliseconds (§6.1)."""
    last = _last_seen(agent)
    quiet = max(0, int((now - last).total_seconds() * 1000))
    recent = quiet <= LANE_IDLE_AFTER_SECONDS * 1000
    if _lane_kind(agent) is LaneKind.LEADER:
        if agent.status == AgentStatus.OFFLINE:
            return LaneState.ENDED, None
        if agent.status == AgentStatus.BUSY and recent:
            return LaneState.RUNNING, None
        return LaneState.IDLE, quiet
    marks = marks or _Marks()
    opened = [r.occurred_at for r in marks.wakes] + ([marks.dispatch.occurred_at] if marks.dispatch else [])
    last_open = max(opened, default=None)
    last_handback = max((r.occurred_at for r in marks.handbacks), default=None)
    handed_back = last_handback is not None and (last_open is None or last_handback >= last_open)
    if handed_back and (agent.status != AgentStatus.BUSY or last <= last_handback + _HANDBACK_GRACE):
        return LaneState.HANDED_BACK, None
    if agent.status == AgentStatus.BUSY:
        return (LaneState.RUNNING, None) if recent else (LaneState.IDLE, quiet)
    if agent.harness == HarnessId.CODEX:
        return LaneState.ENDED, None
    return LaneState.ENDED_UNREPORTED, None


def _lane_markers(marks: _Marks | None, compacts: Sequence[datetime], window: LaneWindow) -> list[LaneMarker]:
    found: list[LaneMarker] = [LaneMarker(at=at, kind=LaneMarkerKind.COMPACT) for at in compacts]
    if marks is not None:
        if marks.dispatch is not None:
            found.append(LaneMarker(at=marks.dispatch.occurred_at, kind=LaneMarkerKind.DISPATCH))
        found += [LaneMarker(at=r.occurred_at, kind=LaneMarkerKind.WAKE) for r in marks.wakes]
        found += [LaneMarker(at=r.occurred_at, kind=LaneMarkerKind.HANDBACK) for r in marks.handbacks]
    return sorted((m for m in found if window.start <= m.at < window.end), key=lambda m: m.at)


def _finished(agent: Agent, state: LaneState) -> bool:
    """A subagent that no longer works: what a session's done count counts."""
    return _lane_kind(agent) is LaneKind.SUBAGENT and state not in _LIVE_STATES


def _dispatch_title(marks: _Marks | None) -> str | None:
    """The title of the dispatch that sent the agent; None when none was recorded or it had none."""
    dispatch = marks.dispatch if marks else None
    return dispatch.title if dispatch is not None and dispatch.title else None


def _lane_title(agent: Agent, marks: _Marks | None) -> tuple[str, LaneTitleSource]:
    """What a lane is called: its dispatch's title, else the agent's name."""
    title = _dispatch_title(marks)
    if title is not None:
        return title, (LaneTitleSource.DISPATCH_TIME_PAIRED if marks.paired_by_time else LaneTitleSource.DISPATCH)
    return agent.name, LaneTitleSource.AGENT_NAME


def build_lane(agent: Agent, marks: _Marks | None, *, now: datetime, window: LaneWindow,
               buckets: Sequence[tuple[int, int, int]] = (), compacts: Sequence[datetime] = (),
               totals: lane_queries.LaneTotalsRow | None = None, task_ids: Sequence[str] = (),
               session_agent_ids: frozenset[str] = frozenset()) -> Lane:
    kind = _lane_kind(agent)
    state, idle = lane_state(agent, marks, now)
    dispatch = marks.dispatch if marks else None
    title, source = _lane_title(agent, marks)
    parent = dispatch.caller_agent_id if dispatch and dispatch.caller_agent_id in session_agent_ids else None
    measured = _measured(agent)
    last_running = bool(totals and totals.last_status == "running" and state in _LIVE_STATES)
    return Lane(
        agent_id=agent.id, session_id=agent.session_id or "", parent_agent_id=parent, kind=kind,
        title=title, title_source=source, agent_name=agent.name,
        agent_type=(dispatch.agent_type if dispatch and dispatch.agent_type else
                    "" if kind is LaneKind.LEADER else agent.role),
        harness=agent.harness, model=agent.model or (dispatch.model if dispatch else ""),
        state=state, idle_ms=idle,
        last_tool=totals.last_tool if totals else None, last_tool_running=last_running,
        started_at=agent.created_at, last_active_at=agent.last_active_at,
        buckets=sorted(buckets), markers=_lane_markers(marks, compacts, window),
        active_ms=totals.active_ms if totals else 0,
        tool_calls=totals.calls if totals else 0, failed_calls=totals.failed if totals else 0,
        output_tokens=agent.output_tokens if measured else None, tokens_measured=measured,
        usage_unmeasurable=agent.usage_unmeasurable, task_ids=list(task_ids),
        resume_count=len(marks.wakes) if marks else 0,
    )


# ── Session lanes ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LaneQuery:
    """What the caller asked for; start/end None means the default window."""

    session_id: str
    start: datetime | None = None
    end: datetime | None = None
    span_all: bool = False
    harness: HarnessId | None = None
    live_only: bool = False
    finished_only: bool = False  # the subagents that no longer work, as a session's done count counts them
    limit: int = 50
    cursor: str | None = None


def _in_window(agent: Agent, state: LaneState, has_buckets: bool, marks: list[LaneMarker],
               window: LaneWindow) -> bool:
    # The whole of a session holds every member, one that left nothing to draw included.
    if window.span_all or has_buckets or marks:
        return True
    overlaps = agent.created_at < window.end and _last_seen(agent) >= window.start
    if _lane_kind(agent) is LaneKind.LEADER:
        return overlaps
    return state in _LIVE_STATES and agent.created_at < window.end


def _peak(buckets: Iterable[tuple[str, int, int, int]]) -> int:
    busy = Counter(index for _, index, calls, _ in buckets if calls)
    return max(busy.values(), default=0)


def _window_runs(runs: Sequence[WorkflowRun], window: LaneWindow) -> list[LaneWorkflowRun]:
    shown = []
    for run in runs:
        start = run.started_at or run.created_at
        end = run.completed_at or run.last_activity_at or start
        if start < window.end and end >= window.start:
            shown.append(LaneWorkflowRun(wf_id=run.wf_id, name=run.name, status=run.status, started_at=start,
                                         completed_at=run.completed_at, agent_count=run.agent_count))
    return shown


async def _optional(label: str, read, default):
    """A secondary source: on failure the answer is marked incomplete instead of failing."""
    try:
        return await read, True
    except Exception:  # noqa: BLE001 - one unreadable source must not hide the lanes
        logger.warning("execution lanes: %s unreadable", label, exc_info=True)
        return default, False


def _query_window(query: LaneQuery, agents: Sequence[Agent], now: datetime) -> LaneWindow:
    if query.span_all:
        return lifetime_window(agents, now)
    if query.start is not None and query.end is not None:
        return aligned_window(query.start, query.end)
    return default_window(agents, now)


def _anchor(members: Sequence[Agent]) -> Agent:
    """The member a session's own facts are read off: its first leader, else its first member."""
    return next((a for a in members if _lane_kind(a) is LaneKind.LEADER), members[0])


def _title_source(session_id: str, members: Sequence[Agent], root_path: str = "") -> session_titles.TitleSource:
    """Where the session's host title is read: its leaders' records name the transcript."""
    anchor = _anchor(members)
    leaders = [a for a in members if _lane_kind(a) is LaneKind.LEADER]
    return session_titles.title_source(session_id, anchor.harness, leaders, root_path=root_path,
                                       origin_node=anchor.origin_node)


async def _session_title(db_url: str, session_id: str, agents: Sequence[Agent]) -> str | None:
    """The session's host title; a transcript no record names is looked for in its project's folder."""
    source = _title_source(session_id, agents)
    project_id = _anchor(agents).project_id
    if not source.transcript_path and project_id:
        project = await StorageRepository(db_url).get_project(project_id)
        if project is not None and project.root_path:
            source = _title_source(session_id, agents, project.root_path)
    return (await session_titles.titles([source])).get(session_id)


def _session_header(session_id: str, agents: Sequence[Agent], leaders: Sequence[Agent], now: datetime,
                    title: str | None) -> LaneSession:
    anchor = _anchor(agents)
    state, idle = lane_state(leaders[0], None, now) if leaders else (None, None)
    return LaneSession(
        session_id=session_id, project_id=anchor.project_id, team_id=anchor.team_id,
        leader_agent_id=leaders[0].id if leaders else None, leader_name=leaders[0].name if leaders else "",
        title=title, harness=anchor.harness, state=state, idle_ms=idle, lane_count=len(agents),
    )


def _lane_order(leader_ids: frozenset[str]):
    """Chronological with the leader first; the key a page cursor resumes after."""
    def key(agent_id: str, created_at: datetime) -> tuple[bool, datetime, str]:
        return agent_id not in leader_ids, created_at, agent_id
    return key


def _page(shown: list[Agent], cursor: str | None, limit: int, order) -> tuple[list[Agent], Agent | None]:
    """The lanes of this page, and the last one when another page follows."""
    first = 0
    if cursor:
        after_at, after_id = decode_cursor(cursor)
        first = bisect.bisect_right([order(a.id, a.created_at) for a in shown], order(after_id, after_at))
    page = shown[first:first + limit]
    return page, (page[-1] if len(shown) > first + limit else None)


async def session_lanes(db_url: str, query: LaneQuery, *, now: datetime | None = None) -> ExecutionLanes | None:
    """The lanes of one session in a window, or None when the session has no agents."""
    now = now or utc_now()
    agents = await lane_queries.session_agents(db_url, [query.session_id])
    if not agents:
        return None
    window = _query_window(query, agents, now)
    records, records_ok = await _optional(
        "dispatch records", AgentDispatchRepository(db_url).for_sessions([query.session_id]), [])
    marks = assign_records(agents, records)
    buckets = await lane_queries.window_buckets(
        db_url, session_id=query.session_id, start=window.start, end=window.end,
        bucket_seconds=window.bucket_seconds)
    by_agent: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for agent_id, index, calls, failed in buckets:
        by_agent[agent_id].append((index, calls, failed))
    compacts, compacts_ok = await _optional(
        "compaction events", lane_queries.compact_times(db_url, query.session_id, window.start, window.end), [])
    runs, runs_ok = await _optional(
        "workflow runs", lane_queries.session_workflow_runs(db_url, query.session_id), [])
    leaders = [a for a in agents if _lane_kind(a) is LaneKind.LEADER]
    leader_ids = frozenset(a.id for a in leaders)

    def compacted(agent: Agent) -> Sequence[datetime]:
        return compacts if agent.id in leader_ids else ()

    def visible(agent: Agent) -> bool:
        lane_marks = marks.get(agent.id)
        state = lane_state(agent, lane_marks, now)[0]
        return (_in_window(agent, state, agent.id in by_agent, _lane_markers(lane_marks, compacted(agent), window),
                           window)
                and (query.harness is None or agent.harness == query.harness)
                and (not query.live_only or state in _LIVE_STATES)
                and (not query.finished_only or _finished(agent, state)))

    shown = [agent for agent in agents if visible(agent)]
    order = _lane_order(leader_ids)
    shown.sort(key=lambda a: order(a.id, a.created_at))
    page, last = _page(shown, query.cursor, query.limit, order)
    ids = [a.id for a in page]
    totals = await lane_queries.lane_totals(db_url, ids)
    links, links_ok = await _optional("task links", lane_queries.task_links(db_url, ids), {})
    session_agent_ids = frozenset(a.id for a in agents)
    shown_ids = frozenset(a.id for a in shown)
    return ExecutionLanes(
        window=window,
        sessions=[_session_header(query.session_id, agents, leaders, now,
                                  await _session_title(db_url, query.session_id, agents))],
        lanes=[build_lane(a, marks.get(a.id), now=now, window=window, buckets=by_agent.get(a.id, ()),
                          compacts=compacted(a), totals=totals.get(a.id), task_ids=links.get(a.id, ()),
                          session_agent_ids=session_agent_ids) for a in page],
        workflow_runs=_window_runs(runs, window),
        totals=LaneTotals(lanes_total=len(agents), lanes_in_window=len(shown),
                          lanes_measured=sum(_measured(a) for a in shown),
                          peak_concurrency=_peak(b for b in buckets if b[0] in shown_ids)),
        complete=records_ok and compacts_ok and runs_ok and links_ok,
        next_cursor=encode_cursor(last.created_at, last.id) if last else None,
    )


# ── What sessions are doing now ──────────────────────────────────────────────


_SessionsMarked = dict[str, tuple[list[Agent], dict[str, _Marks]]]


async def _sessions_marked(db_url: str, session_ids: Iterable[str]) -> _SessionsMarked:
    """Each session's lane agents and their records (assign_records), by session id; a session
    without agents is left out. Two reads, whatever the number of sessions."""
    members: dict[str, list[Agent]] = defaultdict(list)
    for agent in await lane_queries.session_agents(db_url, session_ids):
        members[agent.session_id or ""].append(agent)
    records: dict[str, list[AgentDispatch]] = defaultdict(list)
    for record in await AgentDispatchRepository(db_url).for_sessions(members):
        records[record.session_id].append(record)
    return {session_id: (found, assign_records(found, records.get(session_id, ())))
            for session_id, found in members.items()}


@dataclass(frozen=True)
class SessionWork:
    """A session's subagents by whether they still work, and its latest tool call."""

    subagents_running: int  # running or idle lanes (_LIVE_STATES)
    subagents_done: int  # handed back or ended
    working: tuple[OverviewHelper, ...]  # every one of the running, in the order they were sent out
    finished: tuple[OverviewHelper, ...]  # the latest FINISHED_LISTED of the done, newest first
    last_tool: str | None  # of any member, within ``since``
    last_tool_running: bool
    leader_id: str | None  # the leader seen last: its calls are the session's own steps
    member_ids: tuple[str, ...]


async def session_work(db_url: str, session_ids: Sequence[str], since: datetime, *,
                       now: datetime | None = None) -> dict[str, SessionWork]:
    """What each of these sessions is doing, by session id; a session without agents is left out.

    Lane states are the lanes page's (``lane_state`` over each session's own records). The
    subagents at work are counted and every one listed, those that no longer work counted and
    the latest listed, from the same members; the whole-session view of the lanes, finished
    ones only, holds every one of the done. The latest call is looked for since ``since`` only.
    """
    now = now or utc_now()
    sessions = await _sessions_marked(db_url, session_ids)
    calls = {call.agent_id: call for call in await lane_queries.latest_calls(
        db_url, [a.id for found, _ in sessions.values() for a in found], since)}
    work = {}
    for session_id, (found, marks) in sessions.items():
        helpers = [(a, lane_state(a, marks.get(a.id), now)[0]) for a in found if _lane_kind(a) is LaneKind.SUBAGENT]
        working = sorted(((a, state) for a, state in helpers if not _finished(a, state)),
                         key=lambda item: (item[0].created_at, item[0].id))
        done = sorted(((a, state) for a, state in helpers if _finished(a, state)),
                      key=lambda item: (_last_seen(item[0]), item[0].id), reverse=True)
        latest = max((calls[a.id] for a in found if a.id in calls), key=lambda call: call.at, default=None)
        leaders = [a for a in found if _lane_kind(a) is LaneKind.LEADER]

        def helper(agent: Agent, state: LaneState) -> OverviewHelper:
            return OverviewHelper(agent_id=agent.id, title=_lane_title(agent, marks.get(agent.id))[0], state=state,
                                  harness=agent.harness, started_at=agent.created_at,
                                  last_active_at=agent.last_active_at,
                                  last_tool=calls[agent.id].tool if agent.id in calls else None)

        work[session_id] = SessionWork(
            subagents_running=len(working), subagents_done=len(done),
            working=tuple(helper(a, state) for a, state in working),
            finished=tuple(helper(a, state) for a, state in done[:FINISHED_LISTED]),
            last_tool=latest.tool if latest else None, last_tool_running=bool(latest and latest.running),
            leader_id=max(leaders, key=_last_seen).id if leaders else None,
            member_ids=tuple(a.id for a in found),
        )
    return work


# ── What each member is doing (Agent Live) ───────────────────────────────────


async def add_member_work(db_url: str, members: Sequence[LiveAgent]) -> None:
    """Give each member, in place, the title of the dispatch that sent it and its latest step.

    Dispatches are matched as the lanes match them, over the whole of each member's session:
    one that names no agent goes to the child born closest after it, which may be a member
    not listed. Three reads, whatever the number of members.
    """
    sent = {m.session_id for m in members if m.session_id and m.role != lane_queries.LEADER_ROLE}
    marks: dict[str, _Marks] = {}
    for _, session_marks in (await _sessions_marked(db_url, sent)).values():
        marks.update(session_marks)
    steps = await lane_queries.latest_steps(db_url, [m.id for m in members])
    for member in members:
        member.dispatch_title = _dispatch_title(marks.get(member.id))
        member.last_step = steps.get(member.id)


# ── One lane ─────────────────────────────────────────────────────────────────


def lane_segments(marks: _Marks | None) -> list[LaneSegment]:
    """Each stretch of work: from a dispatch or wake to the first handback after it."""
    if marks is None:
        return []
    opens = sorted([(r.occurred_at, LaneMarkerKind.WAKE) for r in marks.wakes]
                   + ([(marks.dispatch.occurred_at, LaneMarkerKind.DISPATCH)] if marks.dispatch else []))
    closes = sorted(r.occurred_at for r in marks.handbacks)
    segments = []
    for index, (start, opened_by) in enumerate(opens):
        until = opens[index + 1][0] if index + 1 < len(opens) else None
        end = next((at for at in closes if at >= start and (until is None or at <= until)), None)
        segments.append(LaneSegment(start=start, end=end, opened_by=opened_by))
    return segments


def _note(record: AgentDispatch | None, bodies: dict[str, str], names: dict[str, str], *,
          paired: bool = False) -> LaneNote | None:
    if record is None:
        return None
    return LaneNote(at=record.occurred_at, kind=record.kind, title=record.title,
                    body_head=bodies.get(record.id, ""), model=record.model,
                    caller_agent_id=record.caller_agent_id, caller_name=names.get(record.caller_agent_id or "", ""),
                    paired_by_time=paired)


async def lane_detail(db_url: str, agent_id: str, *, now: datetime | None = None) -> LaneDetail | None:
    """One lane over its whole life, with the dispatch and the last handback in full."""
    now = now or utc_now()
    subject = await lane_queries.agent(db_url, agent_id)
    if subject is None or not subject.session_id or subject.role == lane_queries.WORKFLOW_SUBAGENT_ROLE:
        return None
    agents = await lane_queries.session_agents(db_url, [subject.session_id])
    repository = AgentDispatchRepository(db_url)
    records, complete = await _optional("dispatch records", repository.for_sessions([subject.session_id]), [])
    marks = assign_records(agents, records).get(agent_id)
    window = lifetime_window([subject], now)
    buckets = await lane_queries.window_buckets(db_url, agent_ids=[agent_id], start=window.start, end=window.end,
                                                bucket_seconds=window.bucket_seconds)
    compacts: list[datetime] = []
    if _lane_kind(subject) is LaneKind.LEADER:
        compacts, ok = await _optional(
            "compaction events", lane_queries.compact_times(db_url, subject.session_id, window.start, window.end), [])
        complete = complete and ok
    totals = await lane_queries.lane_totals(db_url, [agent_id])
    links, links_ok = await _optional("task links", lane_queries.task_links(db_url, [agent_id]), {})
    (memos, reports), counts_ok = await _optional("bookkeeping calls",
                                                  lane_queries.bookkeeping_calls(db_url, agent_id), (0, 0))
    lane = build_lane(subject, marks, now=now, window=window, buckets=[(i, c, f) for _, i, c, f in buckets],
                      compacts=compacts, totals=totals.get(agent_id), task_ids=links.get(agent_id, ()),
                      session_agent_ids=frozenset(a.id for a in agents))
    handback = max(marks.handbacks, key=lambda r: r.occurred_at) if marks and marks.handbacks else None
    dispatch = marks.dispatch if marks else None
    bodies, bodies_ok = await _optional(
        "dispatch bodies", repository.bodies([r.id for r in (dispatch, handback) if r is not None]), {})
    names = {a.id: a.name for a in agents}
    return LaneDetail(
        lane=lane, window=window,
        dispatch=_note(dispatch, bodies, names, paired=bool(marks and marks.paired_by_time)),
        handback=_note(handback, bodies, names),
        segments=lane_segments(marks),
        usage=LaneUsage(
            output_tokens=subject.output_tokens, input_tokens=subject.input_tokens,
            cache_creation_tokens=subject.cache_creation_tokens, cache_read_tokens=subject.cache_read_tokens,
            reasoning_output_tokens=subject.reasoning_output_tokens, measured_at=subject.tokens_measured_at,
            source=subject.tokens_source.value if subject.tokens_source else None,
            unmeasurable=subject.usage_unmeasurable, ctx_pct=subject.ctx_pct, ctx_tokens=subject.ctx_tokens,
            ctx_window=subject.ctx_window, ctx_measured_at=subject.ctx_measured_at,
        ),
        memo_calls=memos, report_calls=reports,
        complete=complete and links_ok and counts_ok and bodies_ok,
    )


# ── History rows of a project ────────────────────────────────────────────────


def team_wf_id(team: Team) -> str | None:
    """The workflow run a workflow team belongs to (same rule as the dashboard's teamWfId)."""
    configured = team.config.get("workflow_run_id") if isinstance(team.config, dict) else None
    if isinstance(configured, str) and configured:
        return configured
    if team.name.startswith("workflow-") and not team.name.startswith("workflow-session-"):
        return team.name.removeprefix("workflow-")
    return None


def _output_sum(agents: Iterable[Agent]) -> int | None:
    """The output layer summed over measured rows; None when none is measured (not zero)."""
    measured = [a.output_tokens for a in agents if _measured(a)]
    return sum(measured) if measured else None


def _session_summary(session_id: str, members: Sequence[Agent], now: datetime,
                     title: str | None) -> SessionRunSummary:
    """Leader and subagent output side by side, never added; the subagent one with its coverage.

    Unmeasured subagents are classified the way usage attribution classifies them
    (services.usage_coverage.classify_unattributed), so the reasons read the same here
    as on the usage page.
    """
    subagents = [a for a in members if _lane_kind(a) is LaneKind.SUBAGENT]
    reasons = Counter(
        classify_unattributed(a.transcript_path, harness=a.harness, status=a.status, last_active_at=a.last_active_at,
                              now=now, unmeasurable=a.usage_unmeasurable)
        for a in subagents if not _measured(a)
    )
    return SessionRunSummary(
        session_id=session_id, title=title, dispatches_total=len(subagents),
        dispatches_attributed=sum(_measured(a) for a in subagents), unattributed_reasons=dict(reasons),
        subagent_output_tokens=_output_sum(subagents),
        leader_output_tokens=_output_sum(a for a in members if _lane_kind(a) is LaneKind.LEADER),
        started_at=min(a.created_at for a in members), last_active_at=max(_last_seen(a) for a in members),
        strip_buckets=SESSION_STRIP_BUCKETS,
    )


async def project_session_runs(db_url: str, project_id: str, *, limit: int, cursor: str | None = None,
                               only_with_subagents: bool = False, root_path: str = "") -> SessionRunsPage:
    """A page of the project's finished teams, newest first, sessions with their summaries.

    ``root_path`` is the project's folder, where a session whose records name no transcript keeps it.
    """
    after = decode_cursor(cursor) if cursor else None
    rows, total = await lane_queries.finished_teams(db_url, project_id, limit=limit + 1, after=after,
                                                    only_with_subagents=only_with_subagents)
    more, rows = len(rows) > limit, rows[:limit]
    wf_ids = {wf for row in rows if row.kind is SessionRunKind.WORKFLOW and (wf := team_wf_id(row.team))}
    runs, runs_ok = await _optional("workflow runs", lane_queries.workflow_runs_by_wf_id(db_url, wf_ids), {})
    session_ids = {row.session_id for row in rows if row.kind is SessionRunKind.SESSION and row.session_id}
    members: dict[str, list[Agent]] = defaultdict(list)
    for agent in await lane_queries.session_agents(db_url, session_ids):
        members[agent.session_id or ""].append(agent)
    now = utc_now()
    titles = await session_titles.titles(_title_source(sid, found, root_path) for sid, found in members.items())
    summaries = {sid: _session_summary(sid, found, now, titles.get(sid)) for sid, found in members.items()}
    spans = [lane_queries.SessionSpan(
        session_id=sid, agent_ids=tuple(a.id for a in members[sid]), start=summary.started_at,
        end=max(summary.last_active_at, summary.started_at + timedelta(seconds=60)),
        buckets=SESSION_STRIP_BUCKETS) for sid, summary in summaries.items()]
    (active, strips), activity_ok = await _optional(
        "session activity", lane_queries.session_activity(db_url, spans), ({}, {}))
    items = []
    for row in rows:
        summary = None
        if row.kind is SessionRunKind.SESSION:
            summary = summaries.get(row.session_id or "") or SessionRunSummary(session_id=row.session_id)
            if row.session_id in summaries:
                summary = summary.model_copy(update={"active_ms": active.get(row.session_id, 0),
                                                     "strip": strips.get(row.session_id, [])})
        wf_id = team_wf_id(row.team) if row.kind is SessionRunKind.WORKFLOW else None
        items.append(SessionRun(kind=row.kind, team=row.team, run=runs.get(wf_id) if wf_id else None,
                                session=summary, has_subagents=row.has_subagents))
    last = rows[-1].team if more and rows else None
    return SessionRunsPage(items=items, total=total, complete=runs_ok and activity_ok,
                           next_cursor=encode_cursor(last.created_at, last.id) if last else None)
