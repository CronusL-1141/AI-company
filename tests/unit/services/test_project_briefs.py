"""Every project's brief says what that project's summary says, at a fixed number of statements.

The summary reads one project's sessions, transcripts, worktrees and task digest. The list
of projects once built all of that per project and stopped at 200; a project past the cap
showed as inactive.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam.api import session_probe, worktree_probe
from aiteam.api.routes import projects as project_routes
from aiteam.clock import utc_now
from aiteam.services.project_briefs import project_briefs
from aiteam.storage.connection import close_db, get_session
from aiteam.storage.models import ProjectModel
from aiteam.storage.repository import StorageRepository
from aiteam.types import AgentStatus, TaskStatus
from tests.unit._sent_sql import sent_statements

LONG_AGO = timedelta(hours=5)
JUST_NOW = timedelta(minutes=1)


@pytest.fixture
async def repo(tmp_path, monkeypatch, migrated_db):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    repo = StorageRepository(db_url=migrated_db(tmp_path / 'briefs.sqlite'))
    await repo.init_db()
    yield repo
    await close_db()


def _transcript(config_dir: Path, root_path: str, session_id: str, age: timedelta) -> None:
    folder = config_dir / "projects" / session_probe.project_slug(root_path)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    written = (utc_now() - age).timestamp()
    os.utime(path, (written, written))


def _registered(config_dir: Path, session_id: str, status: str) -> None:
    folder = config_dir / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    # This process stands in for the session's: it is alive.
    record = {"pid": os.getpid(), "sessionId": session_id, "status": status}
    (folder / f"{os.getpid()}.json").write_text(json.dumps(record), encoding="utf-8")


async def _leader(repo, project, session_id, age, **fields):
    team = await repo.create_team(f"{project.name}-{session_id.strip() or 'blank'}", "coordinate")
    await repo.update_team(team.id, status="completed")
    leader = await repo.create_agent(team.id, "Leader", "leader", session_id=session_id)
    await repo.update_agent(leader.id, project_id=project.id, last_active_at=utc_now() - age, **fields)


async def _quiet(repo, project, config_dir):
    await repo.create_task(None, "done", project_id=project.id)


async def _active_team(repo, project, config_dir):
    await repo.create_team(f"team-{project.name}", "coordinate", project_id=project.id)


async def _finished_team(repo, project, config_dir):
    team = await repo.create_team(f"team-{project.name}", "coordinate", project_id=project.id)
    await repo.update_team(team.id, status="completed")


async def _tasks(repo, project, config_dir):
    """Every status, a subtask, and a backlog longer than the brief shows."""
    parent = await repo.create_task(None, "waiting", project_id=project.id, priority="low")
    await repo.create_task(None, "subtask", project_id=project.id, parent_id=parent.id, priority="critical")
    for title, horizon, tags in (("long", "long", []), ("mid", "mid", []), ("pinned", "long", ["pinned"])):
        await repo.create_task(None, title, project_id=project.id, horizon=horizon, tags=tags)
    for status in (TaskStatus.COMPLETED, TaskStatus.BLOCKED, TaskStatus.FAILED):
        task = await repo.create_task(None, status.value, project_id=project.id)
        await repo.update_task(task.id, status=status)


async def _running_task(repo, project, config_dir):
    task = await repo.create_task(None, "running", project_id=project.id)
    await repo.update_task(task.id, status=TaskStatus.RUNNING)


async def _written_transcript(repo, project, config_dir):
    _transcript(config_dir, project.root_path, "old", LONG_AGO)
    _transcript(config_dir, project.root_path, "new", JUST_NOW)


async def _old_transcript(repo, project, config_dir):
    _transcript(config_dir, project.root_path, "old", LONG_AGO)


async def _busy_leader(repo, project, config_dir):
    await _leader(repo, project, "busy-session", JUST_NOW, status=AgentStatus.BUSY)


async def _busy_leader_long_silent(repo, project, config_dir):
    await _leader(repo, project, "silent-session", LONG_AGO, status=AgentStatus.BUSY)


async def _busy_leader_without_session(repo, project, config_dir):
    await _leader(repo, project, "  ", JUST_NOW, status=AgentStatus.BUSY)


async def _waiting_leader(repo, project, config_dir):
    await _leader(repo, project, "waiting-session", JUST_NOW, status=AgentStatus.WAITING)


async def _waiting_leader_registered_busy(repo, project, config_dir):
    await _leader(repo, project, "registered-session", JUST_NOW, status=AgentStatus.WAITING)
    _registered(config_dir, "registered-session", "busy")


CASES = {
    _quiet: "inactive", _active_team: "active", _finished_team: "inactive", _tasks: "inactive",
    _running_task: "active", _written_transcript: "active", _old_transcript: "inactive", _busy_leader: "active",
    _busy_leader_long_silent: "inactive", _busy_leader_without_session: "inactive", _waiting_leader: "inactive",
    _waiting_leader_registered_busy: "active",
}


async def test_a_brief_says_what_the_projects_summary_says(repo, tmp_path):
    expected = {}
    for arrange, status in CASES.items():
        project = await repo.create_project(arrange.__name__, root_path=str(tmp_path / arrange.__name__))
        await arrange(repo, project, tmp_path / "claude")
        expected[project.id] = status

    briefs = {brief.project_id: brief.model_dump(mode="json") for brief in await project_briefs(repo, utc_now())}
    assert {project_id: brief["status"] for project_id, brief in briefs.items()} == expected
    for project in await repo.list_projects():
        brief = briefs[project.id]
        summary = await project_routes.project_summary(project.id, repo)
        shared = brief.keys() & summary.keys()
        assert shared == {"status", "active_teams", "pending_tasks", "running_tasks", "last_activity_at", "top_tasks"}
        seen = summary["last_activity_at"]
        assert {key: brief[key] for key in shared} == {
            **{key: summary[key] for key in shared}, "last_activity_at": seen and seen.replace("+00:00", "Z"),
        }, project.name
    tasks = next(briefs[project.id] for project in await repo.list_projects() if project.name == "_tasks")
    assert (tasks["open_tasks"], tasks["completed_tasks"], tasks["pending_tasks"]) == (7, 1, 5)
    assert [task["title"] for task in tasks["top_tasks"]] == ["pinned", "subtask", "mid"]


async def test_the_list_costs_the_same_for_any_number_of_projects(repo, tmp_path, monkeypatch):
    def probed(*_args, **_kwargs):
        raise AssertionError("the list needs neither git nor the contents of a transcript")

    monkeypatch.setattr(worktree_probe, "detect_worktrees", probed)
    monkeypatch.setattr(session_probe, "detect_live_sessions", probed)
    busy = await repo.create_project("first", root_path=str(tmp_path / "first"))
    await _active_team(repo, busy, tmp_path)
    with sent_statements(repo.db_url) as for_one:
        await project_briefs(repo, utc_now())
    async with get_session(repo.db_url) as session:
        # Newest first in the list, so the active one comes last.
        session.add_all(ProjectModel(id=f"p{n}", name=f"project-{n}", root_path=str(tmp_path / f"{n}"),
                                     created_at=busy.created_at + timedelta(seconds=n + 1)) for n in range(250))
    with sent_statements(repo.db_url) as for_many:
        briefs = await project_briefs(repo, utc_now())
    assert len(for_many) == len(for_one) < 10
    assert len(briefs) == 251
    assert (briefs[-1].project_id, briefs[-1].status) == (busy.id, "active"), "no project is left out"
