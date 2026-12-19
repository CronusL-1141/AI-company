"""Read the team and member projections used by the Dashboard overview pages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeVar

from sqlalchemy import CTE, ColumnElement, Select, Subquery, and_, func, or_, select, true
from sqlalchemy.orm import Bundle

from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentModel, TaskModel, TeamModel
from aiteam.types import (
    AgentStatus,
    DashboardAgent,
    DashboardTeamSummary,
    DashboardTotals,
    LiveAgent,
    LiveAgentTeam,
    TaskStatus,
    TeamMembers,
    TeamName,
    TeamStatus,
)

# Column names match the wire model. The two normalizations match AgentModel.to_pydantic.
_MEMBER = Bundle(
    "agent",
    AgentModel.id,
    AgentModel.team_id,
    AgentModel.name,
    AgentModel.role,
    AgentModel.status,
    func.coalesce(AgentModel.origin_node, "").label("origin_node"),
    AgentModel.session_id,
    func.nullif(AgentModel.harness, "").label("harness"),
    AgentModel.last_active_at,
    AgentModel.current_task,
    AgentModel.ctx_pct,
    AgentModel.ctx_tokens,
    AgentModel.ctx_window,
    AgentModel.cc_tool_use_id,
    AgentModel.created_at,
)
_ACTIVE_TASKS = (TaskStatus.PENDING, TaskStatus.RUNNING)
TeamProjection = TypeVar("TeamProjection", bound=TeamMembers)


@dataclass(frozen=True)
class TeamFilter:
    """Which teams a read is about; a field left out lets every team through."""

    origin: str | None = None
    project_scope: str = ""  # the project the request was sent for (X-Project-Id)
    project_id: str = ""
    team_id: str = ""
    status: TeamStatus | None = None


def _team_rows(which: TeamFilter) -> Select:
    status = func.coalesce(func.nullif(TeamModel.status, ""), TeamStatus.ACTIVE)
    columns = select(
        TeamModel.id,
        TeamModel.name,
        TeamModel.project_id,
        status.label("status"),
        func.coalesce(TeamModel.origin_node, "").label("origin_node"),
        TeamModel.created_at,
        # Keep the team list's order when teams tie on timestamp and the join adds member rows.
        func.row_number().over(order_by=TeamModel.created_at.desc()).label("team_order"),
    )
    if which.origin is not None:
        columns = columns.where(func.coalesce(TeamModel.origin_node, "") == which.origin)
    for project in filter(None, (which.project_scope, which.project_id)):
        columns = columns.where(TeamModel.project_id == project)
    if which.team_id:
        columns = columns.where(TeamModel.id == which.team_id)
    if which.status is not None:
        columns = columns.where(status == which.status)
    return columns


def _member_counts(visible_ids: Select) -> Subquery:
    return (
        select(
            AgentModel.team_id,
            func.count().label("agent_count"),
            func.count().filter(AgentModel.role == "leader").label("leader_count"),
            func.count().filter(AgentModel.source == "hook").label("hook_agent_count"),
        )
        .where(AgentModel.team_id.in_(visible_ids))
        .group_by(AgentModel.team_id)
        .subquery()
    )


def _is_listed(recent_members: int | None, visible_ids: Select) -> ColumnElement[bool]:
    """Which members of a team are listed: all, or the working ones and the latest few others.

    A session's team keeps every agent it ever had, hundreds after some days.
    """
    if recent_members is None:
        return true()
    working = AgentModel.status == AgentStatus.BUSY
    if recent_members == 0:
        return working
    others = (
        select(
            AgentModel.id,
            func.row_number().over(
                partition_by=AgentModel.team_id,
                order_by=(AgentModel.last_active_at.desc(), AgentModel.created_at.desc()),
            ).label("place"),
        )
        .where(AgentModel.team_id.in_(visible_ids), ~working)
        .subquery()
    )
    return or_(working, AgentModel.id.in_(select(others.c.id).where(others.c.place <= recent_members)))


async def _read_teams_with_members(
    db_url: str, statement: Select, projection: type[TeamProjection], member: type[DashboardAgent],
) -> list[TeamProjection]:
    teams: dict[str, TeamProjection] = {}
    async with get_session(db_url) as session:
        for team_row, agent_row in await session.execute(statement):
            team = teams.get(team_row.id)
            if team is None:
                team = projection(**team_row._mapping)
                teams[team_row.id] = team
            if agent_row.id is not None:
                team.agents.append(member(**agent_row._mapping))
    return list(teams.values())


def _or_zero(*columns: ColumnElement[int]) -> list[ColumnElement[int]]:
    return [func.coalesce(column, 0).label(column.name) for column in columns]


def _counted_teams(teams: CTE) -> CTE:
    """The teams with their member and task counts, aggregated apart so that the rows of
    one cannot multiply the counts of the other."""
    visible_ids = select(teams.c.id)
    members = _member_counts(visible_ids)
    tasks = (
        select(
            TaskModel.team_id,
            func.count().label("total_task_count"),
            func.count().filter(TaskModel.status.in_(_ACTIVE_TASKS)).label("active_task_count"),
            func.count().filter(TaskModel.status == TaskStatus.COMPLETED).label("completed_task_count"),
        )
        .where(TaskModel.team_id.in_(visible_ids))
        .group_by(TaskModel.team_id)
        .subquery()
    )
    return (
        select(teams, *_or_zero(
            members.c.agent_count, members.c.leader_count, members.c.hook_agent_count,
            tasks.c.active_task_count, tasks.c.completed_task_count, tasks.c.total_task_count,
        ))
        .select_from(teams)
        .outerjoin(members, members.c.team_id == teams.c.id)
        .outerjoin(tasks, tasks.c.team_id == teams.c.id)
        .cte("counted_teams")
    )


async def dashboard_totals(db_url: str, which: TeamFilter) -> DashboardTotals:
    """Teams, members and tasks of every matching team, finished ones included."""
    counted = _counted_teams(_team_rows(which).cte("visible_teams"))
    added_up = (
        func.sum(column).label(column.name) for column in (
            counted.c.agent_count, counted.c.hook_agent_count,
            counted.c.active_task_count, counted.c.completed_task_count,
        )
    )
    statement = select(func.count().label("team_count"), *_or_zero(*added_up)).select_from(counted)
    async with get_session(db_url) as session:
        return DashboardTotals(**(await session.execute(statement)).one()._mapping)


async def dashboard_summary(
    db_url: str, which: TeamFilter, *, current_only: bool = False, recent_members: int | None = None,
) -> list[DashboardTeamSummary]:
    """Read team counts and member detail for the overview's cards.

    ``current_only`` lists the teams something is going on in: active, with a working
    member or with open tasks. ``recent_members``: see _is_listed.
    """
    teams = _team_rows(which).cte("visible_teams")
    counted = _counted_teams(teams)
    shows_members = or_(
        counted.c.status == TeamStatus.ACTIVE,
        and_(counted.c.project_id != "", AgentModel.status == AgentStatus.BUSY),
    )
    team = Bundle("team", *(column for column in counted.c if column.name not in ("team_order", "created_at")))
    statement = (
        select(team, _MEMBER)
        .select_from(counted)
        .outerjoin(AgentModel, and_(
            AgentModel.team_id == counted.c.id, shows_members, _is_listed(recent_members, select(teams.c.id))))
        .order_by(counted.c.team_order, AgentModel.created_at)
    )
    if current_only:
        statement = statement.where(or_(
            counted.c.status == TeamStatus.ACTIVE, counted.c.active_task_count > 0, AgentModel.id.is_not(None)))
    return await _read_teams_with_members(db_url, statement, DashboardTeamSummary, DashboardAgent)


async def live_agents(
    db_url: str, which: TeamFilter, *, recent_members: int | None = None,
) -> list[LiveAgentTeam]:
    """Read the teams' members for Agent Live and the project page (``recent_members``: see _is_listed).

    What each member is doing beyond its row is left for aiteam.services.execution_lanes.add_member_work.
    """
    teams = _team_rows(which).cte("visible_teams")
    counts = _member_counts(select(teams.c.id))
    team = Bundle("team", teams.c.id, teams.c.name, teams.c.created_at,
                  *_or_zero(counts.c.agent_count, counts.c.leader_count))
    statement = (
        select(team, _MEMBER)
        .select_from(teams)
        .outerjoin(counts, counts.c.team_id == teams.c.id)
        .outerjoin(AgentModel, and_(
            AgentModel.team_id == teams.c.id, _is_listed(recent_members, select(teams.c.id))))
        .order_by(teams.c.team_order, AgentModel.created_at)
    )
    return await _read_teams_with_members(db_url, statement, LiveAgentTeam, LiveAgent)


async def team_names(db_url: str, which: TeamFilter, *, limit: int) -> tuple[list[TeamName], int]:
    """The newest matching teams by name, and how many match."""
    teams = _team_rows(which).subquery()
    newest = (
        select(teams.c.id, teams.c.name, teams.c.project_id, teams.c.status)
        .order_by(teams.c.team_order).limit(limit)
    )
    async with get_session(db_url) as session:
        total = await session.scalar(select(func.count()).select_from(teams))
        return [TeamName(**row._mapping) for row in await session.execute(newest)], total or 0
