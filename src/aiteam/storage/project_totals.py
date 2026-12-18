"""Per-project totals and latest rows for a list of projects, each read in one statement for all of them."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select

from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentModel, TaskModel, TeamModel
from aiteam.types import TaskStatus, TeamStatus


@dataclass
class ProjectTotals:
    active_teams: int = 0
    tasks: dict[str, int] = field(default_factory=dict)  # by status, subtasks included
    leader_active_at: datetime | None = None  # latest sign of any session's leader
    completed_since: int = 0  # tasks completed since the time asked for, subtasks included


async def project_totals(db_url: str, *, completed_since: datetime | None = None) -> dict[str, ProjectTotals]:
    """The totals by project id; a project without teams, tasks and leaders is left out.

    ``completed_since`` also counts the tasks each completed since then.
    """
    active_teams = (
        select(TeamModel.project_id, func.count())
        # A team stored without a status is active (TeamModel.to_pydantic).
        .where(TeamModel.project_id.is_not(None), func.coalesce(func.nullif(TeamModel.status, ""), TeamStatus.ACTIVE)
               == TeamStatus.ACTIVE)
        .group_by(TeamModel.project_id)
    )
    tasks = (
        select(TaskModel.project_id, TaskModel.status, func.count())
        .where(TaskModel.project_id.is_not(None))
        .group_by(TaskModel.project_id, TaskModel.status)
    )
    leaders = (
        select(AgentModel.project_id, func.max(AgentModel.last_active_at))
        .where(AgentModel.project_id.is_not(None), AgentModel.role == "leader",
               func.trim(AgentModel.session_id, " \t\r\n") != "")
        .group_by(AgentModel.project_id)
    )
    totals: dict[str, ProjectTotals] = {}
    async with get_session(db_url) as session:
        for project_id, count in await session.execute(active_teams):
            totals.setdefault(project_id, ProjectTotals()).active_teams = count
        for project_id, status, count in await session.execute(tasks):
            totals.setdefault(project_id, ProjectTotals()).tasks[status] = count
        for project_id, last_active_at in await session.execute(leaders):
            totals.setdefault(project_id, ProjectTotals()).leader_active_at = last_active_at
        if completed_since is not None:
            completed = (
                select(TaskModel.project_id, func.count())
                .where(TaskModel.project_id.is_not(None), TaskModel.status == TaskStatus.COMPLETED.value,
                       TaskModel.completed_at >= completed_since)
                .group_by(TaskModel.project_id)
            )
            for project_id, count in await session.execute(completed):
                totals.setdefault(project_id, ProjectTotals()).completed_since = count
    return totals


@dataclass(frozen=True)
class CompletedTask:
    id: str
    project_id: str
    title: str
    completed_at: datetime


async def latest_completed(db_url: str, per_project: int) -> list[CompletedTask]:
    """The ``per_project`` tasks each project completed last, subtasks included, newest first."""
    ranked = (
        select(TaskModel.id, TaskModel.project_id, TaskModel.title, TaskModel.completed_at,
               func.row_number().over(partition_by=TaskModel.project_id,
                                      order_by=(TaskModel.completed_at.desc(), TaskModel.id.desc())).label("n"))
        .where(TaskModel.project_id.is_not(None), TaskModel.status == TaskStatus.COMPLETED.value,
               TaskModel.completed_at.is_not(None))
        .subquery()
    )
    query = (select(ranked.c.id, ranked.c.project_id, ranked.c.title, ranked.c.completed_at)
             .where(ranked.c.n <= per_project).order_by(ranked.c.completed_at.desc(), ranked.c.id.desc()))
    async with get_session(db_url) as session:
        return [CompletedTask(id=row.id, project_id=row.project_id, title=row.title, completed_at=row.completed_at)
                for row in await session.execute(query)]
