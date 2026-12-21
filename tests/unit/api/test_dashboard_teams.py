"""Dashboard team projections read persisted rows through their HTTP routes."""

from collections.abc import AsyncIterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from aiteam.api import deps
from aiteam.api.routes import teams
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.agent_dispatches import AgentDispatchRepository
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.types import AGENT_STEP_TARGET_CHARS, AgentDispatch, DispatchKind, HarnessId, TaskStatus


@pytest.fixture
async def client(tmp_path, monkeypatch, migrated_db) -> AsyncIterator[tuple[httpx.AsyncClient, StorageRepository]]:
    db_url = migrated_db(tmp_path / 'dashboard.db')
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    # get_scoped_repository calls get_repository directly.
    monkeypatch.setattr(deps, "get_repository", lambda: repo)
    manager = TeamManager(repository=repo, memory=MemoryStore(repository=repo))
    app = FastAPI()
    app.include_router(teams.router)
    app.dependency_overrides[deps.get_manager] = lambda: manager
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False,
        ) as http:
            yield http, repo
    finally:
        await get_engine(db_url).dispose()


async def _get_data(http, path, **kwargs):
    response = await http.get(f"/api/teams{path}", **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_dashboard_summary_preserves_status_counts_and_team_visibility(client):
    http, repo = client
    project = await repo.create_project("dashboard")
    active_without_project = await repo.create_team("dashboard", "coordinate")
    completed_with_project = await repo.create_team(
        "completed-with-project", "coordinate", project_id=project.id, config={"private": "team"},
    )
    archived_without_project = await repo.create_team(
        "archived-without-project", "coordinate",
    )

    await repo.update_team(completed_with_project.id, status="completed", origin_node="node-a")
    tied_timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    await repo.update_team(active_without_project.id, created_at=tied_timestamp)
    await repo.update_team(
        archived_without_project.id, status="archived", origin_node="node-b", created_at=tied_timestamp,
    )
    for team in (active_without_project, completed_with_project, archived_without_project):
        agent = await repo.create_agent(
            team_id=team.id, name="hook-member", role="builder", source="hook",
            system_prompt="private", config={"private": "agent"},
        )
        await repo.update_agent(agent.id, origin_node="other-node")
        if team is completed_with_project:
            await repo.update_agent(agent.id, status="busy")
    await repo.create_agent(team_id=completed_with_project.id, name="manual-member", role="builder")

    parent = await repo.create_task(completed_with_project.id, "Parent")
    child = await repo.create_task(completed_with_project.id, "Child", parent_id=parent.id, depth=1)
    await repo.update_task(child.id, status=TaskStatus.RUNNING)
    for status in (TaskStatus.BLOCKED, TaskStatus.COMPLETED, TaskStatus.FAILED):
        task = await repo.create_task(completed_with_project.id, status.value)
        await repo.update_task(task.id, status=status)
    await repo.create_task(None, "Independent task", project_id=project.id)

    old_status = await _get_data(http, f"/{completed_with_project.id}/status")
    assert len(old_status["active_tasks"]) == 2
    assert old_status["completed_tasks"] == 1
    assert old_status["total_tasks"] == 5
    assert len(old_status["agents"]) == 2

    rows = await _get_data(http, "/dashboard/summary")
    old_teams = await _get_data(http, "")
    assert (await _get_data(http, "/dashboard"))["id"] == active_without_project.id
    assert [row["id"] for row in rows] == [row["id"] for row in old_teams]
    by_id = {row["id"]: row for row in rows}
    archived = by_id[archived_without_project.id]
    completed = by_id[completed_with_project.id]
    active = by_id[active_without_project.id]
    assert completed == {
        "id": completed_with_project.id, "name": "completed-with-project",
        "status": "completed", "project_id": project.id, "origin_node": "node-a",
        "agent_count": 2, "leader_count": 0, "hook_agent_count": 1, "active_task_count": 2, "completed_task_count": 1,
        "total_task_count": old_status["total_tasks"],
        "agents": completed["agents"],
    }
    assert [a["name"] for a in completed["agents"]] == ["hook-member"]
    assert completed["agents"][0]["origin_node"] == "other-node"
    assert "config" not in completed["agents"][0]
    assert "system_prompt" not in completed["agents"][0]
    assert [a["name"] for a in active["agents"]] == ["hook-member"]
    assert archived["agents"] == []
    assert (archived["agent_count"], archived["hook_agent_count"]) == (1, 1)
    assert (archived["active_task_count"], archived["completed_task_count"], archived["total_task_count"]) == (0, 0, 0)

    assert await _get_data(http, "/dashboard/summary", params={"origin": "node-a"}) == [completed]
    assert await _get_data(http, "/dashboard/summary", params={"origin": ""}) == [active]
    assert await _get_data(
        http, "/dashboard/summary", headers={"X-Project-Id": project.id},
    ) == [completed]


async def test_live_agents_filter_teams_and_keep_member_origin_and_watermark(client):
    http, repo = client
    project = await repo.create_project("selected", root_path="/fixture/selected")
    other = await repo.create_project("other", root_path="/fixture/other")
    selected = await repo.create_team("selected", "coordinate", project_id=project.id)
    closed = await repo.create_team("closed", "coordinate", project_id=project.id)
    remote = await repo.create_team("remote", "coordinate", project_id=other.id)
    empty = await repo.create_team("empty", "coordinate")

    await repo.update_team(selected.id, origin_node="node-a")
    await repo.update_team(closed.id, origin_node="node-a", status="completed")
    await repo.update_team(remote.id, origin_node="node-b")
    busy = await repo.create_agent(
        team_id=selected.id, name="working", role="leader",
        session_id="session", harness="codex", config={"private": "agent"},
    )
    await repo.update_agent(
        busy.id, origin_node="member-node", project_id=other.id, status="busy",
        current_task="Current work", ctx_tokens=1, ctx_window=100, ctx_pct=1.0,
    )
    waiting = await repo.create_agent(team_id=selected.id, name="waiting", role="builder")
    await repo.create_agent(team_id=closed.id, name="closed-member", role="builder")

    all_visible = await _get_data(http, "/dashboard/live-agents")
    assert [team["id"] for team in all_visible] == [empty.id, remote.id, selected.id]
    assert all_visible[0]["agents"] == all_visible[1]["agents"] == []
    assert set(all_visible[2]) == {"id", "name", "created_at", "agent_count", "leader_count", "agents"}
    assert datetime.fromisoformat(all_visible[2]["created_at"]) == selected.created_at
    assert (all_visible[2]["agent_count"], all_visible[2]["leader_count"]) == (2, 1)
    assert [agent["id"] for agent in all_visible[2]["agents"]] == [busy.id, waiting.id]

    filtered = await _get_data(
        http, "/dashboard/live-agents", params={"origin": "node-a", "project_id": project.id},
    )
    assert filtered == [all_visible[2]]
    assert await _get_data(http, "/dashboard/live-agents", params={"origin": ""}) == [all_visible[0]]
    assert await _get_data(http, "/dashboard/live-agents", params={"project_id": "missing"}) == []
    assert await _get_data(
        http, "/dashboard/live-agents", params={"project_id": project.id},
        headers={"X-Project-Id": other.id},
    ) == []

    old_status = await _get_data(http, f"/{selected.id}/status")
    projected = filtered[0]["agents"][0]
    row_fields = {
        "id", "team_id", "name", "role", "status", "origin_node", "session_id", "harness",
        "last_active_at", "current_task", "ctx_pct", "ctx_tokens", "ctx_window", "ctx_tier",
        "cc_tool_use_id", "created_at",
    }
    assert set(projected) == row_fields | {"dispatch_title", "last_step"}
    assert {key: projected[key] for key in row_fields} == {key: old_status["agents"][0][key] for key in row_fields}
    assert projected["ctx_tier"] == "reuse"
    assert projected["origin_node"] == "member-node"

    await repo.update_agent(busy.id, status="waiting")
    updated = await _get_data(http, "/dashboard/live-agents", params={"project_id": project.id})
    assert updated[0]["agents"][0]["status"] == "waiting"


@contextmanager
def _reads(repo: StorageRepository):
    """The SELECT statements run on the repository's database meanwhile."""
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(statement)

    engine = get_engine(repo.db_url).sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def test_live_agents_say_what_each_member_was_sent_to_do_and_its_latest_step(client):
    """Agent Live's cards read both off this one answer, matched as the session's lanes match
    them, in as many reads for ten members as for four."""
    http, repo = client
    team = await repo.create_team("session-1234abcd", "coordinate")
    leader = await repo.create_agent(team_id=team.id, name="cc-leader", role="leader", session_id="s1")
    named = await repo.create_agent(
        team_id=team.id, name="builder", role="builder", session_id="s1", cc_tool_use_id="h-named")
    codex = await repo.create_agent(
        team_id=team.id, name="Sagan", role="explorer", session_id="s1", cc_tool_use_id="h-codex",
        harness=HarnessId.CODEX)
    quiet = await repo.create_agent(
        team_id=team.id, name="quiet", role="builder", session_id="s1", cc_tool_use_id="h-quiet")
    dispatches = AgentDispatchRepository(repo.db_url)
    await dispatches.record(AgentDispatch(
        id="d-named", session_id="s1", kind=DispatchKind.DISPATCH, subject_host_id="h-named",
        harness=HarnessId.CLAUDE_CODE, title="Write the design", occurred_at=named.created_at))
    # A Codex spawn names no agent: it is the child born closest after it.
    await dispatches.record(AgentDispatch(
        id="d-codex", session_id="s1", kind=DispatchKind.DISPATCH, harness=HarnessId.CODEX,
        title="reviewer", occurred_at=codex.created_at - timedelta(seconds=5)))
    t0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
    await repo.create_activity(named.id, "s1", "Read", "/repo/a.py", timestamp=t0)
    await repo.create_activity(named.id, "s1", "Edit", "/repo/src/b.py", timestamp=t0 + timedelta(minutes=2))
    await repo.create_activity(named.id, "s1", "Grep", "older", timestamp=t0 - timedelta(days=3))
    await repo.create_activity(codex.id, "s1", "Bash", "x" * 300, timestamp=t0 + timedelta(minutes=1))
    await repo.create_activity(leader.id, "s1", "Bash", "git status", timestamp=t0 + timedelta(minutes=3))

    with _reads(repo) as reads:
        teams_read = await _get_data(http, "/dashboard/live-agents")
    members = {member["id"]: member for member in teams_read[0]["agents"]}
    assert (members[named.id]["dispatch_title"], members[named.id]["last_step"]) == (
        "Write the design", {"tool": "Edit", "target": "/repo/src/b.py", "at": "2026-12-01T10:02:00Z"})
    assert members[codex.id]["dispatch_title"] == "reviewer"
    assert members[codex.id]["last_step"]["target"] == "x" * AGENT_STEP_TARGET_CHARS
    assert (members[leader.id]["dispatch_title"], members[leader.id]["last_step"]["target"]) == (None, "git status")
    assert (members[quiet.id]["dispatch_title"], members[quiet.id]["last_step"]) == (None, None)

    # Six more members, in a session of their own, ask nothing more of the database.
    for number in range(6):
        more = await repo.create_agent(
            team_id=team.id, name=f"more-{number}", role="builder", session_id="s2", cc_tool_use_id=f"h-{number}")
        await repo.create_activity(more.id, "s2", "Read", f"/repo/{number}.py", timestamp=t0)
    with _reads(repo) as more_reads:
        assert len((await _get_data(http, "/dashboard/live-agents"))[0]["agents"]) == 10
    assert len(more_reads) == len(reads)


async def _team_with_members(repo, name: str, *, working: int, others: int, **team):
    """A team whose other members were active one minute apart, ``other-0`` first."""
    created = await repo.create_team(name, "coordinate", **team)
    for number in range(working):
        member = await repo.create_agent(team_id=created.id, name=f"working-{number}", role="builder")
        await repo.update_agent(member.id, status="busy", last_active_at=datetime(2026, 9, 1, tzinfo=UTC))
    for number in range(others):
        member = await repo.create_agent(team_id=created.id, name=f"other-{number}", role="builder")
        await repo.update_agent(
            member.id, status="offline", last_active_at=datetime(2026, 9, 1, 10, number, tzinfo=UTC))
    return created


async def test_recent_members_lists_the_working_ones_and_the_latest_others_of_each_team(client):
    http, repo = client
    one = await _team_with_members(repo, "one", working=1, others=4)
    two = await _team_with_members(repo, "two", working=0, others=3)

    async def listed(path, **params) -> dict:
        teams_read = await _get_data(http, path, params=params)
        return {team["id"]: ([agent["name"] for agent in team["agents"]], team["agent_count"]) for team in teams_read}

    for path in ("/dashboard/live-agents", "/dashboard/summary"):
        assert await listed(path, recent_members=2) == {
            one.id: (["working-0", "other-2", "other-3"], 5), two.id: (["other-1", "other-2"], 3)}
        assert await listed(path, recent_members=0) == {one.id: (["working-0"], 5), two.id: ([], 3)}
        assert await listed(path) == {
            one.id: (["working-0", "other-0", "other-1", "other-2", "other-3"], 5),
            two.id: (["other-0", "other-1", "other-2"], 3)}
    assert await listed("/dashboard/live-agents", recent_members=1, team_id=two.id) == {two.id: (["other-2"], 3)}
    assert (await http.get("/api/teams/dashboard/live-agents?recent_members=101")).status_code == 422


async def test_the_current_summary_lists_teams_with_something_going_on_and_counts_every_team(client):
    http, repo = client
    project = await repo.create_project("one", root_path="/fixture/one")
    active = await _team_with_members(repo, "active", working=0, others=1)
    quiet = await _team_with_members(repo, "quiet", working=0, others=2)
    working = await _team_with_members(repo, "still-working", working=1, others=1, project_id=project.id)
    owing = await _team_with_members(repo, "owing", working=0, others=0)
    for team in (quiet, working, owing):
        await repo.update_team(team.id, status="completed")
    await repo.create_task(owing.id, "open")
    finished = await repo.create_task(quiet.id, "finished")
    await repo.update_task(finished.id, status=TaskStatus.COMPLETED)

    async def read(**params) -> tuple[list[str], dict]:
        response = await http.get("/api/teams/dashboard/summary", params=params)
        assert response.status_code == 200, response.text
        return [team["id"] for team in response.json()["data"]], response.json()["totals"]

    totals = {
        "team_count": 4, "agent_count": 5, "hook_agent_count": 0, "active_task_count": 1, "completed_task_count": 1,
    }
    assert await read() == ([owing.id, working.id, quiet.id, active.id], totals)
    assert await read(current=True, recent_members=0) == ([owing.id, working.id, active.id], totals)


async def test_team_names_are_the_newest_matching_teams_with_the_full_count(client):
    http, repo = client
    project = await repo.create_project("one", root_path="/fixture/one")
    old = await repo.create_team("old", "coordinate", project_id=project.id)
    new = await repo.create_team("new", "coordinate", project_id=project.id)
    await repo.update_team(old.id, status="completed")
    elsewhere = await repo.create_team("elsewhere", "coordinate")

    async def names(**params) -> tuple[list[str], int]:
        body = (await http.get("/api/teams/dashboard/names", params=params)).json()
        return [team["name"] for team in body["data"]], body["total"]

    assert await names() == (["elsewhere", "new", "old"], 3)
    assert await names(limit=1) == (["elsewhere"], 3)
    assert await names(project_id=project.id) == (["new", "old"], 2)
    assert await names(project_id=project.id, status="active") == (["new"], 1)
    row = (await _get_data(http, "/dashboard/names", params={"limit": 1}))[0]
    assert row == {"id": elsewhere.id, "name": "elsewhere", "project_id": None, "status": "active"}
    whole_rows = await _get_data(http, "", params={"project_id": project.id, "status": "active"})
    assert [team["id"] for team in whole_rows] == [new.id]
