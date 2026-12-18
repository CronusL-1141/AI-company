"""The state of every project, for a page that shows a row per project."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from aiteam.api.session_probe import LIVE_WINDOW
from aiteam.clock import ensure_utc
from aiteam.loop.task_wall_engine import OPEN_STATUSES, backlog_sort_key
from aiteam.services.project_sessions import project_activity
from aiteam.storage.project_totals import ProjectTotals, project_totals
from aiteam.storage.repository import StorageRepository
from aiteam.types import ProjectBrief, ProjectTopTask, Task, TaskStatus

BRIEF_TOP_TASKS = 3


def backlog_by_project(pending: Iterable[Task], now: datetime) -> dict[str, list[Task]]:
    """Pending tasks by project id, each project's in backlog order (the task wall's)."""
    backlog: dict[str, list[Task]] = {}
    for task in sorted(pending, key=lambda task: backlog_sort_key(task, now)):
        backlog.setdefault(task.project_id or "", []).append(task)
    return backlog


def project_status(active_teams: int, running_tasks: int, live_session: bool) -> Literal["active", "inactive"]:
    return "active" if active_teams or running_tasks or live_session else "inactive"


async def project_briefs(repo: StorageRepository, now: datetime) -> list[ProjectBrief]:
    """A brief of every project, in the order of the project list.

    Says what each project's summary says, from a fixed number of statements: the list
    has no use for the sessions, worktrees and digest a summary is built from.
    """
    projects = await repo.list_projects()
    totals = await project_totals(repo.db_url)
    backlog = backlog_by_project(await repo.list_wall_tasks(None, status=TaskStatus.PENDING), now)
    activity = await project_activity(
        {project.id: project.root_path or "" for project in projects},
        await repo.find_agents_by_role("leader", active_since=now - LIVE_WINDOW), now,
    )

    briefs = []
    for project in projects:
        total = totals.get(project.id, ProjectTotals())
        seen = activity[project.id]
        running = total.tasks.get(TaskStatus.RUNNING.value, 0)
        signs = [datetime.fromisoformat(seen.last_active_at)] if seen.last_active_at else []
        if total.leader_active_at:
            signs.append(ensure_utc(total.leader_active_at))
        briefs.append(ProjectBrief(
            project_id=project.id,
            status=project_status(total.active_teams, running, seen.live),
            active_teams=total.active_teams,
            pending_tasks=total.tasks.get(TaskStatus.PENDING.value, 0),
            running_tasks=running,
            open_tasks=sum(total.tasks.get(status, 0) for status in OPEN_STATUSES),
            completed_tasks=total.tasks.get(TaskStatus.COMPLETED.value, 0),
            last_activity_at=max(signs, default=None),
            top_tasks=[ProjectTopTask(id=task.id, title=task.title, priority=task.priority, horizon=task.horizon)
                       for task in backlog.get(project.id, [])[:BRIEF_TOP_TASKS]],
        ))
    return briefs
