"""Team status reads only the task rows and memos it sends over HTTP."""

from datetime import UTC, datetime

import httpx
from fastapi import FastAPI
from sqlalchemy import event

from aiteam.api.deps import get_manager
from aiteam.api.routes import teams
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import get_engine
from aiteam.storage.models import TaskMemoModel, TaskModel
from aiteam.storage.repository import StorageRepository


async def test_team_status_counts_history_without_loading_it(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'team-status.db'}"
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    project = await repo.create_project("local", root_path=str(tmp_path / "local"))
    foreign = await repo.create_project("foreign", root_path=str(tmp_path / "foreign"))
    team = await repo.create_team("team", "coordinate", project_id=project.id)
    other_team = await repo.create_team("other", "coordinate", project_id=project.id)
    pending = await repo.create_task(team.id, "pending", config={"memo": [{"content": "legacy"}]})
    running = await repo.create_task(team.id, "running", status="running")
    await repo.update_task(pending.id, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    await repo.update_task(running.id, created_at=datetime(2026, 1, 2, tzinfo=UTC))
    stale = await repo.add_task_memo(running.id, "stale")
    latest = await repo.add_task_memo(running.id, "current", supersedes=stale.id)
    for status in ("completed", "failed", "blocked"):
        task = await repo.create_task(team.id, status, status=status)
        await repo.add_task_memo(task.id, f"history for {status}")
    await repo.create_task(team.id, "foreign pending", project_id=foreign.id)
    await repo.create_task(team.id, "foreign completed", project_id=foreign.id, status="completed")
    await repo.create_task(other_team.id, "other team completed", status="completed")
    await repo.create_task(None, "project-only running", project_id=project.id, status="running")

    scoped = StorageRepository(db_url=db_url, project_scope=project.id)
    app = FastAPI()
    app.include_router(teams.router)
    app.dependency_overrides[get_manager] = lambda: TeamManager(scoped)
    loaded_tasks, loaded_memos = [], []

    def observe_task(row, _context):
        loaded_tasks.append(row.id)

    def observe_memo(row, _context):
        loaded_memos.append(row.id)

    event.listen(TaskModel, "load", observe_task)
    event.listen(TaskMemoModel, "load", observe_memo)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            response = await client.get(f"/api/teams/{team.name}/status")
            assert response.status_code == 200, response.text
            status = response.json()["data"]
            assert status["total_tasks"] == 5
            assert status["completed_tasks"] == 1
            assert [task["id"] for task in status["active_tasks"]] == [running.id, pending.id]
            assert [task["status"] for task in status["active_tasks"]] == ["running", "pending"]
            running_view, pending_view = status["active_tasks"]
            assert [memo["content"] for memo in running_view["config"]["memo"]] == ["current"]
            assert pending_view["config"]["memo"] == [{"content": "legacy"}]
            assert loaded_tasks == [running.id, pending.id]
            assert loaded_memos == [latest.id]

            loaded_tasks.clear()
            loaded_memos.clear()
            response = await client.get(f"/api/teams/{other_team.id}/status")
            assert response.status_code == 200, response.text
            status = response.json()["data"]
            assert status["total_tasks"] == status["completed_tasks"] == 1
            assert status["active_tasks"] == loaded_tasks == loaded_memos == []
    finally:
        event.remove(TaskMemoModel, "load", observe_memo)
        event.remove(TaskModel, "load", observe_task)
        await get_engine(db_url).dispose()
