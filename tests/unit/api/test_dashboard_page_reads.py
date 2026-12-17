"""The bounded reads behind the Dashboard's project, meeting, event and workflow pages, over HTTP."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api import deps
from aiteam.api.routes import activities, events, meetings, projects, workflows
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import MeetingStatus, TaskStatus, WorkflowRun


@pytest.fixture
async def client(tmp_path, monkeypatch) -> AsyncIterator[tuple[httpx.AsyncClient, StorageRepository]]:
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'pages.db'}")
    await repo.init_db()
    app = FastAPI()
    app.dependency_overrides[deps.get_repository] = lambda: repo
    # get_scoped_repository calls get_repository directly.
    monkeypatch.setattr(deps, "get_repository", lambda: repo)
    for module in (activities, events, meetings, projects, workflows):
        app.include_router(module.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False,
    ) as http:
        yield http, repo
    await close_db()


async def _get(http, path, **params):
    response = await http.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_project_briefs_carry_the_same_state_as_each_projects_summary(client, tmp_path):
    http, repo = client
    busy = await repo.create_project("busy", root_path=str(tmp_path / "busy"))
    quiet = await repo.create_project("quiet", root_path=str(tmp_path / "quiet"))
    team = await repo.create_team("team", "coordinate", project_id=busy.id)
    running = await repo.create_task(team.id, "running", project_id=busy.id)
    await repo.update_task(running.id, status=TaskStatus.RUNNING)
    await repo.create_task(team.id, "waiting", project_id=busy.id, priority="critical")
    done = await repo.create_task(team.id, "done", project_id=busy.id)
    await repo.update_task(done.id, status=TaskStatus.COMPLETED)

    page = await _get(http, "/api/projects/briefs")
    assert page["total"] == 2
    briefs = {brief["project_id"]: brief for brief in page["data"]}
    assert {key: briefs[busy.id][key] for key in ("status", "active_teams", "open_tasks", "completed_tasks")} == {
        "status": "active", "active_teams": 1, "open_tasks": 2, "completed_tasks": 1}
    assert [task["title"] for task in briefs[busy.id]["top_tasks"]] == ["waiting"]
    assert (briefs[quiet.id]["status"], briefs[quiet.id]["open_tasks"]) == ("inactive", 0)
    for project in (busy, quiet):
        summary = await _get(http, f"/api/projects/{project.id}/summary")
        shared = briefs[project.id].keys() & summary.keys()
        assert shared == {"status", "active_teams", "pending_tasks", "running_tasks", "last_activity_at", "top_tasks"}
        assert {key: briefs[project.id][key] for key in shared} == {key: summary[key] for key in shared}
    limited = await _get(http, "/api/projects/briefs", limit=1)
    assert (len(limited["data"]), limited["total"]) == (1, 2)


async def test_meetings_of_every_team_come_in_one_page_with_counts(client):
    http, repo = client
    team = await repo.create_team("team", "coordinate")
    other = await repo.create_team("other", "coordinate")
    ended = await repo.create_meeting(team.id, "ended")
    await repo.update_meeting(ended.id, status=MeetingStatus.CONCLUDED.value)
    await repo.create_meeting(other.id, "running")

    page = await _get(http, "/api/meetings")
    assert [meeting["topic"] for meeting in page["data"]] == ["running", "ended"]
    assert (page["total"], page["by_status"]) == (2, {"active": 1, "concluded": 1})
    page = await _get(http, "/api/meetings", status="concluded", limit=1)
    assert ([meeting["id"] for meeting in page["data"]], page["total"]) == ([ended.id], 1)
    assert page["by_status"] == {"active": 1, "concluded": 1}, "the other status keeps its count"
    page = await _get(http, "/api/meetings", project_id="missing")
    assert (page["data"], page["total"]) == ([], 0)
    assert (await http.get("/api/meetings?limit=201")).status_code == 422


async def test_events_of_several_types_come_in_one_request(client):
    http, repo = client
    for event_type in ("task.failed", "task.created", "task.failure_analyzed"):
        await repo.create_event(event_type, "source", {})
    page = await _get(http, "/api/events", any_type=["task.failed", "task.failure_analyzed"])
    assert [event["type"] for event in page["data"]] == ["task.failure_analyzed", "task.failed"]


async def test_workflow_cards_leave_the_result_to_the_runs_own_page(client):
    http, repo = client
    await repo.upsert_workflow_run(WorkflowRun(
        wf_id="wf_1", name="run", status="completed", summary="s" * 1000, result={"report": "long"}))
    [card] = (await _get(http, "/api/workflows", fields="card"))["data"]
    [full] = (await _get(http, "/api/workflows"))["data"]
    assert (card["result"], len(card["summary"])) == (None, workflows.CARD_SUMMARY_CHARS)
    assert (full["result"], len(full["summary"])) == ({"report": "long"}, 1000)
    assert card == {**full, "result": None, "summary": card["summary"]}


async def test_activity_rows_leave_out_what_a_table_does_not_show(client):
    http, repo = client
    team = await repo.create_team("team", "coordinate")
    agent = await repo.create_agent(team.id, "one", "builder")
    started = datetime(2026, 9, 1, tzinfo=UTC)
    for minute in range(2):
        await repo.create_activity(
            agent.id, "session", "Bash", input_summary="i" * 400, output_summary="output", status="error",
            duration_ms=5, error="failed", timestamp=started + timedelta(minutes=minute))
    path = f"/api/teams/{team.id}/activities"
    [row, _] = (await _get(http, path, fields="row"))["data"]
    [full, _] = (await _get(http, path))["data"]
    assert row == {**full, "session_id": "", "output_summary": "", "error": None,
                   "input_summary": "i" * activities.ROW_INPUT_CHARS}
    assert (full["output_summary"], full["error"], full["status"]) == ("output", "failed", "error")
