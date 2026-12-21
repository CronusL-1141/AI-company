"""The bounded reads behind the Dashboard's project, meeting, event and workflow pages, over HTTP."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api import deps
from aiteam.api.event_bus import EventBus
from aiteam.api.routes import activities, events, meetings, projects, workflows
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import MeetingStatus, WorkflowRun


@pytest.fixture
async def client(tmp_path, monkeypatch, migrated_db) -> AsyncIterator[tuple[httpx.AsyncClient, StorageRepository]]:
    repo = StorageRepository(db_url=migrated_db(tmp_path / 'pages.db'))
    await repo.init_db()
    app = FastAPI()
    app.dependency_overrides[deps.get_repository] = lambda: repo
    # Writes announce themselves; nothing here listens.
    bus = EventBus(repo=repo)
    bus.emit = AsyncMock(return_value=None)
    app.dependency_overrides[deps.get_event_bus] = lambda: bus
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


async def test_a_meeting_started_from_the_page_keeps_its_agenda_lines_across_requests(client):
    # The body the Dashboard's new-meeting dialog sends (api/meetings.ts useCreateMeeting).
    http, repo = client
    team = await repo.create_team("team", "coordinate")
    agenda = "Pick a release day\n- who ships\n- who checks"
    created = await http.post(f"/api/teams/{team.id}/meetings",
                              json={"topic": "Release day", "participants": [], "agenda": agenda})
    assert created.status_code == 201, created.text
    meeting_id = created.json()["data"]["id"]

    one = (await _get(http, f"/api/meetings/{meeting_id}"))["data"]
    listed = next(m for m in (await _get(http, "/api/meetings"))["data"] if m["id"] == meeting_id)
    for read in (one, listed):
        assert read["topic"] == "Release day"
        assert read["meta_json"]["agenda"] == agenda, "the agenda keeps its lines"


async def test_an_agenda_only_comes_in_as_long_text_and_a_topic_stays_one_line(client):
    http, repo = client
    team = await repo.create_team("team", "coordinate")
    hidden = await http.post(f"/api/teams/{team.id}/meetings", json={"topic": "t", "agenda": "a\u200bb"})
    assert hidden.status_code == 422, "an agenda is held to long text's rules"
    # Through meta_json it would skip those rules: it is not taken from there.
    smuggled = await http.post(f"/api/teams/{team.id}/meetings",
                               json={"topic": "t", "meta_json": {"agenda": "a\u200bb", "kept": 1}})
    assert smuggled.status_code == 201, smuggled.text
    meta = (await _get(http, f"/api/meetings/{smuggled.json()['data']['id']}"))["data"]["meta_json"]
    assert meta == {"kept": 1}
    # Why the agenda cannot ride in the topic: a topic is one line.
    folded = await http.post(f"/api/teams/{team.id}/meetings", json={"topic": "Title\n\nline 1\nline 2"})
    assert folded.json()["data"]["topic"] == "Title line 1 line 2"


async def test_one_request_brings_the_newest_events_of_each_type(client):
    http, repo = client
    for event_type in ("task.failure_analyzed", "task.failed", "task.created", "task.failed", "task.failed"):
        await repo.create_event(event_type, "source", {})
    page = await _get(http, "/api/events", each_type=["task.failure_analyzed", "task.failed"], limit=2)
    assert [event["type"] for event in page["data"]] == ["task.failure_analyzed", "task.failed", "task.failed"]
    assert (await http.get("/api/events?each_type=task.failed&type_prefix=task.")).status_code == 422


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
    assert row == {key: full[key] for key in (
        "id", "agent_id", "tool_name", "input_summary", "timestamp", "duration_ms", "status")}
    assert row["input_summary"] == "i" * 400, "the table shows it whole on hover"
    assert (full["output_summary"], full["error"], full["status"]) == ("output", "failed", "error")
