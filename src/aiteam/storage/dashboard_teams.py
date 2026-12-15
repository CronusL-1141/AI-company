"""Read the team and member projections used by the Dashboard overview pages."""

from __future__ import annotations

from typing import TypeVar

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.orm import Bundle

from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentModel, TaskModel, TeamModel
from aiteam.types import AgentStatus, DashboardAgent, DashboardTeamSummary, LiveAgentTeam, TaskStatus, TeamStatus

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
)
_ACTIVE_TASKS = (TaskStatus.PENDING, TaskStatus.RUNNING)
TeamProjection = TypeVar("TeamProjection", bound=LiveAgentTeam)


def _team_rows(origin: str | None, project_scope: str) -> Select:
    columns = select(
        TeamModel.id,
        TeamModel.name,
        TeamModel.project_id,
        func.coalesce(func.nullif(TeamModel.status, ""), TeamStatus.ACTIVE).label("status"),
        func.coalesce(TeamModel.origin_node, "").label("origin_node"),
        # Keep the team list's order when teams tie on timestamp and the join adds member rows.
        func.row_number().over(order_by=TeamModel.created_at.desc()).label("team_order"),
    )
    if origin is not None:
        columns = columns.where(func.coalesce(TeamModel.origin_node, "") == origin)
    if project_scope:
        columns = columns.where(TeamModel.project_id == project_scope)
    return columns


async def _read_teams_with_members(
    db_url: str, statement: Select, projection: type[TeamProjection],
) -> list[TeamProjection]:
    teams: dict[str, TeamProjection] = {}
    async with get_session(db_url) as session:
        for team_row, agent_row in await session.execute(statement):
            team = teams.get(team_row.id)
            if team is None:
                team = projection(**team_row._mapping)
                teams[team_row.id] = team
            if agent_row.id is not None:
                team.agents.append(DashboardAgent(**agent_row._mapping))
    return list(teams.values())


async def dashboard_summary(
    db_url: str, *, origin: str | None, project_scope: str,
) -> list[DashboardTeamSummary]:
    """Count all visible teams, with member detail for the overview and project cards."""
    teams = _team_rows(origin, project_scope).cte("visible_teams")
    visible_ids = select(teams.c.id)
    # Aggregate member and task rows separately so they cannot multiply each other's counts.
    agent_counts = (
        select(
            AgentModel.team_id,
            func.count().label("agent_count"),
            func.count().filter(AgentModel.source == "hook").label("hook_agent_count"),
        )
        .where(AgentModel.team_id.in_(visible_ids))
        .group_by(AgentModel.team_id)
        .subquery()
    )
    task_counts = (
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
    team = Bundle(
        "team",
        teams.c.id,
        teams.c.name,
        teams.c.project_id,
        teams.c.status,
        teams.c.origin_node,
        func.coalesce(agent_counts.c.agent_count, 0).label("agent_count"),
        func.coalesce(agent_counts.c.hook_agent_count, 0).label("hook_agent_count"),
        func.coalesce(task_counts.c.active_task_count, 0).label("active_task_count"),
        func.coalesce(task_counts.c.completed_task_count, 0).label("completed_task_count"),
        func.coalesce(task_counts.c.total_task_count, 0).label("total_task_count"),
    )
    shows_members = or_(
        teams.c.status == TeamStatus.ACTIVE,
        and_(teams.c.project_id != "", AgentModel.status == AgentStatus.BUSY),
    )
    statement = (
        select(team, _MEMBER)
        .select_from(teams)
        .outerjoin(agent_counts, agent_counts.c.team_id == teams.c.id)
        .outerjoin(task_counts, task_counts.c.team_id == teams.c.id)
        .outerjoin(AgentModel, and_(AgentModel.team_id == teams.c.id, shows_members))
        .order_by(teams.c.team_order, AgentModel.created_at)
    )
    return await _read_teams_with_members(db_url, statement, DashboardTeamSummary)


async def live_agents(
    db_url: str, *, origin: str | None, project_scope: str, project_id: str | None,
) -> list[LiveAgentTeam]:
    """Read members of the active teams selected by Agent Live."""
    rows = _team_rows(origin, project_scope).subquery()
    team = Bundle("team", rows.c.id, rows.c.name)
    statement = (
        select(team, _MEMBER)
        .select_from(rows)
        .outerjoin(AgentModel, AgentModel.team_id == rows.c.id)
        .where(rows.c.status == TeamStatus.ACTIVE)
        .order_by(rows.c.team_order, AgentModel.created_at)
    )
    if project_id:
        statement = statement.where(rows.c.project_id == project_id)
    return await _read_teams_with_members(db_url, statement, LiveAgentTeam)
