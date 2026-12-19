"""What the Dashboard's side rail and overview page show, in one small answer.

The rail is on every page, so this reads only what it draws: the projects; the sessions
at work in each (``project_sessions.live_sessions``, a project summary's test) and what
they are doing (``execution_lanes.session_work``); and per project a few task facts:
counts, the blocked tasks, the top of the backlog and the latest finished. The task
facts follow the task-wall digest's rules (subtasks included, its 7-day window, blocked
days from status changes, the backlog order), read in a fixed number of statements for
every project instead of a digest per project.

A part that cannot be read is None in the answer, never empty or zero.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import datetime, timedelta
from pathlib import PurePath
from typing import TypeVar

from aiteam.api.session_probe import LIVE_WINDOW
from aiteam.loop.task_wall_engine import CLOSED_WINDOW_DAYS, summarize_activity
from aiteam.services import execution_lanes
from aiteam.services.project_briefs import BRIEF_TOP_TASKS, backlog_by_project
from aiteam.services.project_sessions import live_sessions
from aiteam.storage import lane_queries
from aiteam.storage.project_totals import ProjectTotals, latest_completed, project_totals
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    Overview,
    OverviewBlockedTask,
    OverviewDoneTask,
    OverviewProject,
    OverviewSession,
    OverviewTask,
    Project,
    TaskStatus,
)

logger = logging.getLogger(__name__)

# Each project's latest finished tasks: a picked project lists this many.
DONE_PER_PROJECT = 6

T = TypeVar("T")


async def _optional(label: str, read: Awaitable[T]) -> T | None:
    """One part of the answer: None, and a log line, when it cannot be read."""
    try:
        return await read
    except Exception:  # noqa: BLE001 - one unreadable part must not hide the others
        logger.warning("overview: %s unreadable", label, exc_info=True)
        return None


def _projects(projects: list[Project], totals: dict[str, ProjectTotals] | None) -> list[OverviewProject]:
    rows = []
    for project in projects:
        row = OverviewProject(project_id=project.id, name=project.name)
        if totals is not None:
            total = totals.get(project.id, ProjectTotals())
            row = row.model_copy(update={
                "completed_7d": total.completed_since,
                "running": total.tasks.get(TaskStatus.RUNNING.value, 0),
                "blocked": total.tasks.get(TaskStatus.BLOCKED.value, 0),
                "pending": total.tasks.get(TaskStatus.PENDING.value, 0),
            })
        rows.append(row)
    return rows


async def _blocked(repo: StorageRepository, now: datetime) -> list[OverviewBlockedTask]:
    tasks = [task for task in await repo.list_wall_tasks(None, status=TaskStatus.BLOCKED) if task.project_id]
    items = summarize_activity(tasks, await repo.list_task_status_records([task.id for task in tasks]), now).items
    rows = [OverviewBlockedTask(
        id=task.id, project_id=task.project_id or "", title=task.title,
        reason=task.waiting_on.reason if task.waiting_on else task.status_note,
        blocked_days=round(items[task.id].blocked_days or 0.0, 2),
    ) for task in tasks]
    return sorted(rows, key=lambda row: (-row.blocked_days, row.id))


async def _next(repo: StorageRepository, now: datetime) -> list[OverviewTask]:
    backlog = backlog_by_project(await repo.list_wall_tasks(None, status=TaskStatus.PENDING), now)
    return [OverviewTask(id=task.id, project_id=project_id, title=task.title)
            for project_id, tasks in backlog.items() if project_id for task in tasks[:BRIEF_TOP_TASKS]]


async def _done(repo: StorageRepository) -> list[OverviewDoneTask]:
    return [OverviewDoneTask(id=row.id, project_id=row.project_id, title=row.title, completed_at=row.completed_at)
            for row in await latest_completed(repo.db_url, DONE_PER_PROJECT)]


def folder_of(path: str, root_path: str) -> str | None:
    """Where a written file is, as a person names it: inside the project from its root, else the
    last two folders. None when the input is not a path."""
    if not path.startswith(("/", "~")) and not (len(path) > 2 and path[1] == ":"):
        return None
    folder = PurePath(path).parent
    if root_path:
        try:
            inside = folder.relative_to(root_path)
            return inside.as_posix() if inside.parts else PurePath(root_path).name
        except ValueError:
            pass
    return PurePath(*folder.parts[-2:]).as_posix() if len(folder.parts) > 1 else None


async def _sessions(
    repo: StorageRepository, roots: dict[str, str], order: dict[str, int], now: datetime, origin: str | None,
) -> tuple[list[OverviewSession], bool]:
    live, complete = await live_sessions(repo, roots, now)
    rows = [(project_id, row) for project_id, found in live.items() for row in found
            if origin is None or row["origin_node"] == origin]
    work = await _optional("session lanes", execution_lanes.session_work(
        repo.db_url, [row["session_id"] for _, row in rows], now - LIVE_WINDOW, now=now))
    untitled = [a for _, row in rows if not row["title"] and work and row["session_id"] in work
                for a in work[row["session_id"]].member_ids]
    written = await _optional("written files", lane_queries.latest_written_files(repo.db_url, untitled)) or {}
    sessions = []
    for project_id, row in sorted(rows, key=lambda item: order[item[0]]):
        doing = (work or {}).get(row["session_id"])
        # Without its lanes these stay unknown (None), never zero.
        what = {} if doing is None else {
            "leader_id": doing.leader_id, "last_tool": doing.last_tool, "last_tool_running": doing.last_tool_running,
            "subagents_running": doing.subagents_running, "subagents_done": doing.subagents_done,
            "subagents_working": list(doing.working), "subagents_finished": list(doing.finished)}
        latest = max((written[a] for a in (doing.member_ids if doing else ()) if a in written), default=None)
        sessions.append(OverviewSession(
            session_id=row["session_id"], project_id=project_id, origin_node=row["origin_node"],
            harness=row["harness"], title=row["title"],
            started_at=row["started_at"], last_active_at=row["last_active_at"],
            folder=folder_of(latest[1], roots[project_id]) if latest and not row["title"] else None, **what,
        ))
    return sessions, complete


async def overview(repo: StorageRepository, now: datetime, origin: str | None = None) -> Overview:
    """The overview; ``origin`` keeps the sessions of that node only (empty: not recorded), the
    task facts are every node's as before."""
    projects = await repo.list_projects()
    roots = {project.id: project.root_path or "" for project in projects}
    order = {project.id: index for index, project in enumerate(projects)}
    totals, blocked, upcoming, done, observed = await asyncio.gather(
        _optional("task counts", project_totals(repo.db_url, completed_since=now - timedelta(days=CLOSED_WINDOW_DAYS))),
        _optional("blocked tasks", _blocked(repo, now)),
        _optional("backlog", _next(repo, now)),
        _optional("finished tasks", _done(repo)),
        _optional("sessions", _sessions(repo, roots, order, now, origin)),
    )
    sessions, complete = observed if observed is not None else (None, False)
    return Overview(as_of=now, projects=_projects(projects, totals), sessions=sessions, sessions_complete=complete,
                    blocked=blocked, next=upcoming, done=done)
