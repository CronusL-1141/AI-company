"""Whatever a page shows, a write to it reaches the open page.

The Dashboard refetches a query when the service says a table it reads was written
(aiteam.api.table_changes, dashboard/src/api/refreshRules.ts). Rules written from event
names alone missed changes: a failed task is announced as a status change, a failure
analysis and a session's container team are not announced at all.

This side makes each kind of write through its real entry (route or hook) on the real app
and records what a connected page is sent, with the tables whose rows really differ
afterwards; and for each request a page repeats on demand, the tables it reads.
dashboard/tests/page-refresh.test.mjs plays that record, dashboard/tests/fixtures/page-refresh.json,
to the real rules: every query that reads a changed table must be fetched again.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.session_probe import project_slug
from aiteam.api.table_changes import table_change_feed
from aiteam.api.ws.manager import ws_manager
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import close_db
from aiteam.storage.models import Base
from aiteam.storage.repository import StorageRepository
from tests.unit._sent_sql import sent_statements

RECORD = Path(__file__).resolve().parents[3] / "dashboard/tests/fixtures/page-refresh.json"

# What the queries of a page ask again on demand, by query family (the first part of the query
# key), with PROJECT, TEAM and so on for ids. The Dashboard's side holds the hooks to these
# addresses. The lists of events are asked for every project: for one, they also read whose
# task, team and agent each event is about.
REQUESTS = [
    ("teams", "/api/teams?project_id=PROJECT&status=active"),
    ("teams", "/api/teams/TEAM/agents"),
    ("team-names", "/api/teams/dashboard/names"),
    ("team-live-agents", "/api/teams/dashboard/live-agents?recent_members=0"),
    ("meetings", "/api/meetings?limit=60&offset=0"),
    ("meetings", "/api/meetings/MEETING"),
    ("meetings", "/api/meetings/MEETING/messages"),
    ("activities", "/api/agents/AGENT/activities?limit=50"),
    ("tasks", "/api/tasks/TASK"),
    ("tasks", "/api/tasks/TASK/subtasks"),
    ("tasks", "/api/tasks/TASK/memo"),
    ("task-wall", "/api/task-wall/waiting-user"),
    ("notices", "/api/notices/summary?language=en"),
    ("notices", "/api/notices?status=waiting&language=en&limit=50"),
    ("briefings", "/api/leader-briefings?status=pending&real_only=true"),
    ("project-task-wall", "/api/projects/PROJECT/task-wall?limit=500&fields=card"),
    ("events", "/api/events?limit=50"),
    ("failure-events", "/api/events?limit=100&each_type=task.failure_analyzed&each_type=task.failed"),
    ("decisions", "/api/decisions?team_id=TEAM&limit=50"),
    ("workflows", "/api/workflows?fields=card"),
    ("workflows", "/api/workflows/RUN"),
    ("workflows", "/api/workflows/RUN/agents"),
    ("projects", "/api/projects"),
    ("projects", "/api/projects/PROJECT"),
    ("projects", "/api/projects/briefs"),
    ("projects", "/api/projects/PROJECT/summary"),
    ("overview", "/api/overview"),
]


class _Page:
    """A connected Dashboard: the WebSocket's other end, subscribed to everything."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def accept(self) -> None: ...

    async def send_text(self, message: str) -> None:
        self.messages.append(json.loads(message))


class _Service:
    def __init__(self, http: httpx.AsyncClient, db_path: Path, page: _Page) -> None:
        self.http, self.db_path, self.page = http, db_path, page
        self.writes: dict[str, dict] = {}
        self._idle = asyncio.all_tasks()

    async def settled(self) -> None:
        """Everything the last request left running is done, and its messages are sent."""
        for _ in range(3):
            for _ in range(5):
                await asyncio.sleep(0)
            while busy := asyncio.all_tasks() - self._idle - {asyncio.current_task()}:
                await asyncio.wait(busy)

    def rows(self) -> dict[str, list]:
        with closing(sqlite3.connect(self.db_path)) as con:
            return {table: con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                    for table in Base.metadata.tables}

    async def write(self, what: str, method: str, path: str, body: dict | None = None) -> dict:
        """Make one write and record what the page was told of it."""
        await self.settled()
        before = self.rows()
        self.page.messages.clear()
        response = await self.http.request(method, path, json=body)
        assert response.is_success, (what, response.text)
        answer = response.json()
        assert answer.get("success", True), (what, answer)
        await self.settled()
        after = self.rows()
        self.writes[what] = {
            "changed": sorted(table for table in after if after[table] != before[table]),
            "events": sorted({m["event_type"] for m in self.page.messages if m["type"] == "event"}),
            "tables": sorted({t for m in self.page.messages if m["type"] == "changed" for t in m["tables"]}),
        }
        return answer

    async def hook(self, event: str, **payload) -> None:
        await self.write(f"hook {event}", "POST", "/api/hooks/event", {
            "hook_event_name": event, "session_id": "0c0c0c0c-0000-4000-8000-000000000c0c", **payload})


@pytest.fixture
async def service(tmp_path, monkeypatch) -> AsyncIterator[_Service]:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    db_path = tmp_path / "pages.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{db_path}")
    await repo.init_db()
    bus = EventBus(repo=repo)
    for name, value in (("_repository", repo), ("_event_bus", bus),
                        ("_manager", TeamManager(repository=repo, memory=MemoryStore(repository=repo))),
                        ("_hook_translator", HookTranslator(repo=repo, event_bus=bus))):
        monkeypatch.setattr(deps, name, value)
    page = _Page()
    await ws_manager.connect("page-refresh", page)
    ws_manager.subscribe("page-refresh", "*")
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://127.0.0.1") as http,
        table_change_feed(gather_seconds=0),
    ):
        service = _Service(http, db_path, page)
        yield service
        await service.settled()
    ws_manager.disconnect("page-refresh")
    await close_db()


async def _build_up(service: _Service, root: Path) -> dict[str, str]:
    """Each kind of write that adds to a page or changes it, through its entry; returns the ids REQUESTS needs."""
    write, hook = service.write, service.hook
    project = (await write("create a project", "POST", "/api/projects", {
        "name": "pages", "root_path": str(root)}))["data"]["id"]
    await write("rename a project", "PUT", f"/api/projects/{project}", {"description": "changed"})

    await hook("SessionStart", cwd=str(root), source="startup")
    await hook("SubagentStart", cwd=str(root), agent_id="a0a0a0a0a0a0a0a0a", agent_type="builder")
    for event in ("PreToolUse", "PostToolUse"):
        await hook(event, cwd=str(root), tool_name="Bash", tool_input={"command": "true"}, tool_use_id="toolu_1")
    await hook("SubagentStop", cwd=str(root), agent_id="a0a0a0a0a0a0a0a0a", agent_type="builder")
    await hook("Stop", cwd=str(root))
    await hook("SessionEnd", cwd=str(root), reason="other")

    [team] = (await service.http.get("/api/teams")).json()["data"]
    team_path = f"/api/teams/{team['id']}"
    await write("a team is reopened in the project", "PUT", team_path, {"status": "active", "project_id": project})
    agent = (await write("register an agent", "POST", f"{team_path}/agents", {
        "name": "reviewer", "role": "reviewer"}))["data"]["id"]
    await write("set an agent's status", "PUT", f"/api/agents/{agent}/status", {
        "status": "busy", "current_task": "reading"})

    task = (await write("create a task", "POST", f"/api/projects/{project}/tasks", {
        "title": "first", "description": "", "team_id": team["id"]}))["data"]["id"]
    await write("start a task", "PUT", f"/api/tasks/{task}", {"status": "running", "assigned_to": agent})
    await write("add a progress memo", "POST", f"/api/tasks/{task}/memo", {
        "content": "half way", "author": "reviewer", "type": "progress"})
    await write("a task waits on the user", "PUT", f"/api/tasks/{task}", {
        "waiting_on": {"kind": "user", "reason": "choose"}})
    await write("a task fails", "PUT", f"/api/tasks/{task}", {
        "status": "failed", "result": "boom", "waiting_on": None})
    await write("analyse a failure", "POST", f"{team_path}/failure-analysis", {"task_id": task})
    await write("diagnose a failure", "POST", f"/api/tasks/{task}/diagnose")
    await write("complete a task", "PUT", f"/api/tasks/{task}/complete", {"result": "done"})
    await write("report an issue", "POST", f"{team_path}/issues", {"title": "broken", "description": "it broke"})
    await write("create tasks together", "POST", f"/api/projects/{project}/tasks/batch", {
        "idempotency_key": "batch-1", "tasks": [{"key": "second", "title": "second", "assigned_to": agent}]})

    notice = "/api/notices/api_down:pages"
    await write("a notice waits on the user", "POST", "/api/notices", {
        "key": "api_down:pages", "catalog_id": "api_down"})
    await write("snooze a notice", "POST", f"{notice}/snooze?hours=1")
    await write("clear a notice", "POST", f"{notice}/clear")
    # Left waiting, so the reads below are those of a list with a row in it.
    await service.http.post("/api/notices", json={"key": "api_down:waiting", "catalog_id": "api_down"})
    decision = (await write("ask the user to decide", "POST", "/api/leader-briefings", {
        "title": "choose", "project_id": project}))["id"]
    await write("resolve a decision", "PUT", f"/api/leader-briefings/{decision}/resolve", {"resolution": "A"})
    other = (await service.http.post("/api/leader-briefings", json={"title": "another"})).json()["id"]
    await write("dismiss a decision", "PUT", f"/api/leader-briefings/{other}/dismiss")

    meeting = (await write("open a meeting", "POST", f"{team_path}/meetings", {
        "topic": "review", "participants": ["reviewer"]}))["data"]["id"]
    await write("speak in a meeting", "POST", f"/api/meetings/{meeting}/messages", {
        "agent_id": agent, "agent_name": "reviewer", "content": "agreed"})
    await write("conclude a meeting", "PUT", f"/api/meetings/{meeting}/conclude", {"summary": "agreed", "force": True})

    run = "wf_0a0a0a0a-0a0"
    saved = root.parent / "claude/projects" / project_slug(str(root)) / f"a-session/workflows/{run}.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({
        "runId": run, "workflowName": "review", "status": "completed", "agentCount": "1",
        "startTime": "1781262063681", "workflowProgress": [
            {"type": "workflow_agent", "index": 1, "label": "one", "agentId": "b0b0b0b0b0b0b0b0b", "state": "done"}],
    }), encoding="utf-8")
    await write("a workflow run is read", "POST", "/api/workflows/reconcile", {"project_dir": str(root)})

    return {"PROJECT": project, "TEAM": team["id"], "AGENT": agent, "TASK": task, "MEETING": meeting, "RUN": run}


async def _take_down(service: _Service, ids: dict[str, str]) -> None:
    await service.write("delete an agent", "DELETE", f"/api/agents/{ids['AGENT']}")
    await service.write("finish a team", "PUT", f"/api/teams/{ids['TEAM']}", {"status": "completed"})
    await service.write("delete a team", "DELETE", f"/api/teams/{ids['TEAM']}")
    await service.write("delete a project", "DELETE", f"/api/projects/{ids['PROJECT']}")


async def _tables_read(service: _Service, path: str) -> list[str]:
    with sent_statements(deps.get_repository().db_url) as sent:
        response = await service.http.get(path)
    assert response.status_code == 200, response.text
    names = {name for sql, _ in sent for name in re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", sql)}
    return sorted(names & Base.metadata.tables.keys())


async def test_the_recorded_writes_and_reads_are_what_the_service_does(service, tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    ids = await _build_up(service, root)
    reads = []
    for family, request in REQUESTS:
        path = request
        for name, value in ids.items():
            path = path.replace(name, value)
        reads.append({"family": family, "request": request, "tables": await _tables_read(service, path)})
    await _take_down(service, ids)

    for what, seen in service.writes.items():
        assert set(seen["changed"]) <= set(seen["tables"]), f"{what}: a change no page is told of"
    actual = {"reads": reads, "writes": service.writes}
    if actual != json.loads(RECORD.read_text(encoding="utf-8") if RECORD.exists() else "null"):
        fresh = tmp_path / RECORD.name
        fresh.write_text(json.dumps(actual, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        pytest.fail(f"{RECORD.name} no longer says what the service does. Look at the difference; if it is meant, "
                    f"copy {fresh} over it and run the Dashboard's tests.")
