"""SQL reads behind the execution lanes (aiteam.services.execution_lanes).

Every activity read is bounded by a session or a set of agents first, then by time: a
time window alone holds the rows of every session on the machine, and reading them took
9.8 s on a 3.9 GB database (docs/subagent-execution-lanes-design.md §4.5). Counting
happens in SQL; what comes back is sparse bucket counts and per-agent totals, never
activity rows. tests/unit/storage/test_lane_queries.py holds every statement here to
that with EXPLAIN QUERY PLAN.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Integer, String, bindparam, select, text

from aiteam.storage.compressed_columns import CompressedText
from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentModel, TeamModel, WorkflowRunModel
from aiteam.storage.utc_type import UtcDateTime
from aiteam.types import (
    AGENT_STEP_TARGET_CHARS,
    AGENT_TASK_LINK_FROM_KIND,
    AGENT_TASK_LINK_TO_KIND,
    AGENT_TASK_LINK_TYPE,
    LANE_ACTIVE_SLOT_SECONDS,
    Agent,
    AgentStep,
    SessionRunKind,
    Team,
    WorkflowRun,
)

LEADER_ROLE = "leader"
# Workflow fan-out agents are drawn as their run's summary bar, not as lanes.
WORKFLOW_SUBAGENT_ROLE = "workflow-subagent"
COMPACT_EVENT = "session.compact_completed"
# Tool names (Claude Code and Codex spell the MCP prefix differently) of the two
# bookkeeping calls a lane's drawer counts.
MEMO_TOOL_PATTERN = "mcp%task_memo_add"
REPORT_TOOL_PATTERN = "mcp%report_save"

# A finished team's kind, its session and whether it has subagents, in SQL, so the
# history list can filter and page on them. A session container is marked in its
# config (older ones only by the session-<8 hex> name); a workflow team names its run.
_SESSION_KIND_SQL = (
    "(json_extract(t.config, '$.kind') = 'session'"
    " OR t.name GLOB 'session-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]')"
)
_WORKFLOW_KIND_SQL = (
    "(json_extract(t.config, '$.workflow_run_id') IS NOT NULL"
    " OR (t.name LIKE 'workflow-%' AND t.name NOT LIKE 'workflow-session-%'))"
)
_KIND_SQL = (
    f"CASE WHEN {_SESSION_KIND_SQL} THEN '{SessionRunKind.SESSION.value}'"
    f" WHEN {_WORKFLOW_KIND_SQL} THEN '{SessionRunKind.WORKFLOW.value}'"
    f" ELSE '{SessionRunKind.TEAM.value}' END"
)
_TEAM_SESSION_SQL = (
    "coalesce(json_extract(t.config, '$.owner_session_id'),"
    " (SELECT l.session_id FROM agents AS l WHERE l.id = t.leader_agent_id))"
)
_HAS_SUBAGENTS_SQL = (
    f"(EXISTS (SELECT 1 FROM agents AS m WHERE m.team_id = t.id AND m.role != '{LEADER_ROLE}')"
    f" OR ({_SESSION_KIND_SQL} AND EXISTS (SELECT 1 FROM agents AS s WHERE s.session_id = {_TEAM_SESSION_SQL}"
    f" AND s.role NOT IN ('{LEADER_ROLE}', '{WORKFLOW_SUBAGENT_ROLE}'))))"
)
# A session container gets its project_id from the startup back-fill (aiteam.api.deps),
# so one closed since the API started may not carry it yet: its leader's project is
# the same authority that back-fill uses. Workflow teams are never claimed this way.
_FINISHED_TEAMS_WHERE = (
    "t.status IN ('completed', 'archived') AND (t.project_id = :project_id"
    f" OR (t.project_id IS NULL AND {_SESSION_KIND_SQL} AND EXISTS (SELECT 1 FROM agents AS p"
    " WHERE p.id = t.leader_agent_id AND p.project_id = :project_id)))"
)


def epoch_seconds(value: datetime) -> int:
    return int(value.timestamp())


@dataclass(frozen=True)
class LaneTotalsRow:
    """An agent's lifetime tool activity, and its latest call."""

    calls: int
    failed: int
    active_ms: int
    last_at: datetime | None
    last_tool: str | None
    last_status: str | None


@dataclass(frozen=True)
class FinishedTeamRow:
    team: Team
    kind: SessionRunKind
    session_id: str | None
    has_subagents: bool


@dataclass(frozen=True)
class SessionSpan:
    """One session's lane agents and the stretch its history strip covers."""

    session_id: str
    agent_ids: tuple[str, ...]
    start: datetime
    end: datetime
    buckets: int


async def session_agents(db_url: str, session_ids: Iterable[str]) -> list[Agent]:
    """The lane agents of these sessions: the leader and its subagents, workflow fan-out left out."""
    ids = sorted(set(session_ids))
    if not ids:
        return []
    query = (select(AgentModel)
             .where(AgentModel.session_id.in_(ids), AgentModel.role != WORKFLOW_SUBAGENT_ROLE)
             .order_by(AgentModel.created_at, AgentModel.id))
    async with get_session(db_url) as session:
        return [row.to_pydantic() for row in await session.scalars(query)]


async def agent(db_url: str, agent_id: str) -> Agent | None:
    async with get_session(db_url) as session:
        row = await session.get(AgentModel, agent_id)
        return row.to_pydantic() if row is not None else None


def _in_list(name: str, values: Sequence[str]) -> tuple[str, list]:
    """An expanding IN parameter (SQLAlchemy renders one placeholder per value)."""
    return f":{name}", [bindparam(name, list(values), expanding=True)]


BucketRow = tuple[str, int, int, int]  # agent id, bucket index, calls, failed calls
Strip = list[tuple[int, int]]  # sparse (bucket index, calls)


async def window_buckets(db_url: str, *, start: datetime, end: datetime, bucket_seconds: int,
                         session_id: str | None = None, agent_ids: Sequence[str] = ()) -> list[BucketRow]:
    """(agent id, bucket index, calls, failed calls) for each non-empty bucket of the window.

    Bounded by the session, or by the agents when no session is given.
    """
    if session_id is not None:
        scope, params = "session_id = :session_id", [bindparam("session_id", session_id)]
    elif agent_ids:
        placeholder, params = _in_list("agent_ids", agent_ids)
        scope = f"agent_id IN {placeholder}"
    else:
        return []
    statement = text(
        "SELECT agent_id, (CAST(strftime('%s', timestamp) AS INTEGER) - :start_s) / :bucket AS bucket,"
        " COUNT(*) AS calls, SUM(status = 'error') AS failed"
        f" FROM agent_activities WHERE {scope} AND timestamp >= :start AND timestamp < :end"
        " GROUP BY agent_id, bucket"
    ).bindparams(
        *params,
        bindparam("start", start, type_=UtcDateTime), bindparam("end", end, type_=UtcDateTime),
        bindparam("start_s", epoch_seconds(start), type_=Integer),
        bindparam("bucket", bucket_seconds, type_=Integer),
    )
    async with get_session(db_url) as session:
        return [(row.agent_id, int(row.bucket), int(row.calls), int(row.failed or 0))
                for row in await session.execute(statement)]


async def lane_totals(db_url: str, agent_ids: Sequence[str]) -> dict[str, LaneTotalsRow]:
    """Lifetime totals per agent, with the tool and status of its latest call.

    SQLite takes the bare columns of a query with a single max() from the row that
    holds the maximum, which is the latest call.
    """
    if not agent_ids:
        return {}
    placeholder, params = _in_list("agent_ids", agent_ids)
    statement = text(
        "SELECT agent_id, COUNT(*) AS calls, SUM(status = 'error') AS failed,"
        f" COUNT(DISTINCT CAST(strftime('%s', timestamp) AS INTEGER) / {LANE_ACTIVE_SLOT_SECONDS}) AS slots,"
        " max(timestamp) AS last_at, tool_name, status"
        f" FROM agent_activities WHERE agent_id IN {placeholder} GROUP BY agent_id"
    ).bindparams(*params).columns(last_at=UtcDateTime)
    async with get_session(db_url) as session:
        return {
            row.agent_id: LaneTotalsRow(
                calls=int(row.calls), failed=int(row.failed or 0),
                active_ms=int(row.slots) * LANE_ACTIVE_SLOT_SECONDS * 1000,
                last_at=row.last_at, last_tool=row.tool_name, last_status=row.status,
            )
            for row in await session.execute(statement)
        }


@dataclass(frozen=True)
class LatestCall:
    """An agent's latest tool call: which tool, when, and whether it had not finished."""

    agent_id: str
    at: datetime
    tool: str | None
    running: bool


async def latest_calls(db_url: str, agent_ids: Sequence[str], since: datetime) -> list[LatestCall]:
    """Each agent's latest tool call since ``since``; an agent without one is left out."""
    if not agent_ids:
        return []
    placeholder, params = _in_list("agent_ids", agent_ids)
    statement = text(
        "SELECT agent_id, max(timestamp) AS at, tool_name, status FROM agent_activities"
        f" WHERE agent_id IN {placeholder} AND timestamp >= :since GROUP BY agent_id"
    ).bindparams(*params, bindparam("since", since, type_=UtcDateTime)).columns(at=UtcDateTime)
    async with get_session(db_url) as session:
        return [LatestCall(agent_id=row.agent_id, at=row.at, tool=row.tool_name, running=row.status == "running")
                for row in await session.execute(statement)]


async def latest_steps(db_url: str, agent_ids: Sequence[str]) -> dict[str, AgentStep]:
    """Each agent's latest tool call, whenever it was, by agent id; an agent without one is left out.

    One index seek per agent (the newest row of ix_agent_activities_agent_time), not a read
    of its whole history.
    """
    if not agent_ids:
        return {}
    statement = text(
        "SELECT a.agent_id, a.timestamp AS at, a.tool_name, a.input_summary"
        " FROM agent_activities AS a WHERE a.rowid IN (SELECT (SELECT l.rowid FROM agent_activities AS l"
        " WHERE l.agent_id = ids.value ORDER BY l.timestamp DESC LIMIT 1) FROM json_each(:ids) AS ids)"
    ).bindparams(bindparam("ids", json.dumps(sorted(set(agent_ids))))).columns(
        at=UtcDateTime, input_summary=CompressedText)
    async with get_session(db_url) as session:
        return {row.agent_id: AgentStep(tool=row.tool_name, at=row.at,
                                        target=(row.input_summary or "")[:AGENT_STEP_TARGET_CHARS])
                for row in await session.execute(statement)}


# Calls whose input summary is the file they write (Claude Code; a Codex patch names none there).
FILE_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


async def latest_written_files(db_url: str, agent_ids: Sequence[str]) -> dict[str, tuple[datetime, str]]:
    """The file each agent wrote last, with when, by agent id; an agent that wrote none is left out."""
    if not agent_ids:
        return {}
    placeholder, params = _in_list("agent_ids", agent_ids)
    tools, tool_params = _in_list("tools", FILE_WRITE_TOOLS)
    statement = text(
        "SELECT a.agent_id, a.timestamp AS at, a.input_summary FROM agent_activities AS a"
        " JOIN (SELECT agent_id, max(timestamp) AS at FROM agent_activities"
        f" WHERE agent_id IN {placeholder} AND tool_name IN {tools} GROUP BY agent_id) AS w"
        f" ON a.agent_id = w.agent_id AND a.timestamp = w.at WHERE a.tool_name IN {tools}"
    ).bindparams(*params, *tool_params).columns(at=UtcDateTime, input_summary=CompressedText)
    async with get_session(db_url) as session:
        return {row.agent_id: (row.at, row.input_summary or "") for row in await session.execute(statement)}


async def compact_times(db_url: str, session_id: str, start: datetime, end: datetime) -> list[datetime]:
    """When the session's own context was compacted, within the window.

    A sub-agent's compaction names its ``agent_id``; those stored before that was
    recorded cannot be told apart and count as the session's.
    """
    statement = text(
        "SELECT timestamp FROM events WHERE type = :type AND source = :source"
        " AND json_extract(data, '$.agent_id') IS NULL"
        " AND timestamp >= :start AND timestamp < :end ORDER BY timestamp"
    ).bindparams(
        bindparam("type", COMPACT_EVENT), bindparam("source", f"session:{session_id}"),
        bindparam("start", start, type_=UtcDateTime), bindparam("end", end, type_=UtcDateTime),
    ).columns(timestamp=UtcDateTime)
    async with get_session(db_url) as session:
        return [row.timestamp for row in await session.execute(statement)]


async def session_workflow_runs(db_url: str, session_id: str) -> list[WorkflowRun]:
    query = (select(WorkflowRunModel).where(WorkflowRunModel.session_id == session_id)
             .order_by(WorkflowRunModel.started_at))
    async with get_session(db_url) as session:
        return [row.to_pydantic() for row in await session.scalars(query)]


async def workflow_runs_by_wf_id(db_url: str, wf_ids: Iterable[str]) -> dict[str, WorkflowRun]:
    ids = sorted(set(wf_ids))
    if not ids:
        return {}
    async with get_session(db_url) as session:
        rows = await session.scalars(select(WorkflowRunModel).where(WorkflowRunModel.wf_id.in_(ids)))
        return {row.wf_id: row.to_pydantic() for row in rows}


async def task_links(db_url: str, agent_ids: Sequence[str]) -> dict[str, list[str]]:
    """The tasks each agent worked on (agent -worked_on-> task edges)."""
    if not agent_ids:
        return {}
    placeholder, params = _in_list("agent_ids", agent_ids)
    statement = text(
        "SELECT from_id, to_id FROM knowledge_links"
        f" WHERE from_id IN {placeholder} AND from_kind = :from_kind AND to_kind = :to_kind"
        " AND link_type = :link_type ORDER BY created_at"
    ).bindparams(
        *params, bindparam("from_kind", AGENT_TASK_LINK_FROM_KIND),
        bindparam("to_kind", AGENT_TASK_LINK_TO_KIND), bindparam("link_type", AGENT_TASK_LINK_TYPE),
    )
    links: dict[str, list[str]] = {}
    async with get_session(db_url) as session:
        for row in await session.execute(statement):
            links.setdefault(row.from_id, []).append(row.to_id)
    return links


async def bookkeeping_calls(db_url: str, agent_id: str) -> tuple[int, int]:
    """How many task memos and reports this agent wrote (its own tool calls)."""
    statement = text(
        "SELECT SUM(tool_name LIKE :memo) AS memos, SUM(tool_name LIKE :report) AS reports"
        " FROM agent_activities WHERE agent_id = :agent_id AND status != 'error'"
    ).bindparams(
        bindparam("agent_id", agent_id), bindparam("memo", MEMO_TOOL_PATTERN),
        bindparam("report", REPORT_TOOL_PATTERN),
    )
    async with get_session(db_url) as session:
        row = (await session.execute(statement)).one()
        return int(row.memos or 0), int(row.reports or 0)


def _finished_teams_filter(only_with_subagents: bool) -> str:
    return _FINISHED_TEAMS_WHERE + (f" AND {_HAS_SUBAGENTS_SQL}" if only_with_subagents else "")


async def finished_teams(db_url: str, project_id: str, *, limit: int, after: tuple[datetime, str] | None,
                         only_with_subagents: bool) -> tuple[list[FinishedTeamRow], int]:
    """A page of the project's finished teams, newest first, and how many there are in all."""
    where = _finished_teams_filter(only_with_subagents)
    params = [bindparam("project_id", project_id)]
    page_where = where
    if after is not None:
        page_where += " AND (t.created_at < :after_at OR (t.created_at = :after_at AND t.id < :after_id))"
        params_page = [*params, bindparam("after_at", after[0], type_=UtcDateTime),
                       bindparam("after_id", after[1], type_=String)]
    else:
        params_page = params
    page = text(
        f"SELECT t.id, {_KIND_SQL} AS kind, {_TEAM_SESSION_SQL} AS session_id,"
        f" {_HAS_SUBAGENTS_SQL} AS has_subagents"
        f" FROM teams AS t WHERE {page_where} ORDER BY t.created_at DESC, t.id DESC LIMIT :limit"
    ).bindparams(*params_page, bindparam("limit", limit, type_=Integer))
    count = text(f"SELECT COUNT(*) FROM teams AS t WHERE {where}").bindparams(*params)
    async with get_session(db_url) as session:
        found = list(await session.execute(page))
        total = int((await session.execute(count)).scalar() or 0)
        teams = {row.id: row.to_pydantic() for row in await session.scalars(
            select(TeamModel).where(TeamModel.id.in_([row.id for row in found])))} if found else {}
    rows = [FinishedTeamRow(team=teams[row.id], kind=SessionRunKind(row.kind), session_id=row.session_id,
                            has_subagents=bool(row.has_subagents))
            for row in found if row.id in teams]
    return rows, total


async def session_activity(db_url: str, spans: Sequence[SessionSpan]) -> tuple[dict[str, int], dict[str, Strip]]:
    """Per session: active time of its lane agents (ms), and its history strip (sparse buckets)."""
    spans = [span for span in spans if span.agent_ids]
    if not spans:
        return {}, {}
    values, params = [], []
    for index, span in enumerate(spans):
        length = max(1, epoch_seconds(span.end) - epoch_seconds(span.start))
        values.append(f"(:s{index}, :b{index}, :l{index}, :n{index})")
        params += [bindparam(f"s{index}", span.session_id, type_=String),
                   bindparam(f"b{index}", epoch_seconds(span.start), type_=Integer),
                   bindparam(f"l{index}", length, type_=Integer),
                   bindparam(f"n{index}", span.buckets, type_=Integer)]
    agent_ids = sorted({agent_id for span in spans for agent_id in span.agent_ids})
    placeholder, agent_params = _in_list("agent_ids", agent_ids)
    statement = text(
        f"WITH spans(session_id, start_s, length_s, buckets) AS (VALUES {', '.join(values)}),"
        " calls AS (SELECT a.session_id, CAST(strftime('%s', a.timestamp) AS INTEGER) AS at_s"
        f" FROM agent_activities AS a WHERE a.session_id IN (SELECT session_id FROM spans)"
        f" AND a.agent_id IN {placeholder})"
        f" SELECT c.session_id, -1 AS bucket, COUNT(DISTINCT c.at_s / {LANE_ACTIVE_SLOT_SECONDS}) AS n"
        " FROM calls AS c GROUP BY c.session_id"
        " UNION ALL"
        " SELECT c.session_id, min(sp.buckets - 1, max(0, (c.at_s - sp.start_s) * sp.buckets / sp.length_s))"
        " AS bucket, COUNT(*) AS n FROM calls AS c JOIN spans AS sp ON sp.session_id = c.session_id"
        " GROUP BY c.session_id, bucket"
    ).bindparams(*params, *agent_params)
    active: dict[str, int] = {}
    strips: dict[str, Strip] = {}
    async with get_session(db_url) as session:
        for row in await session.execute(statement):
            if row.bucket == -1:
                active[row.session_id] = int(row.n) * LANE_ACTIVE_SLOT_SECONDS * 1000
            else:
                strips.setdefault(row.session_id, []).append((int(row.bucket), int(row.n)))
    for strip in strips.values():
        strip.sort()
    return active, strips
