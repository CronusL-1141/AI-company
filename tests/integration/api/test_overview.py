"""GET /api/overview: what the Dashboard's side rail and overview show, read back from the database.

Every fact is written through its real entry (project and task routes, hook reports) and
read by a later request, so a field the answer builds in memory but the database does
not hold cannot pass. A part the service cannot read is None, never empty or zero.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.services import overview as overview_service
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository


@dataclass
class _Service:
    http: httpx.AsyncClient
    tmp: Path

    async def project(self, name: str) -> tuple[str, Path]:
        root = self.tmp / name
        root.mkdir()
        answer = await self.http.post("/api/projects", json={"name": name, "root_path": str(root)})
        assert answer.status_code == 201, answer.text
        return answer.json()["data"]["id"], root

    async def task(self, project_id: str, title: str, **change) -> str:
        answer = await self.http.post(f"/api/projects/{project_id}/tasks", json={"title": title, "description": ""})
        assert answer.status_code == 201, answer.text
        task_id = answer.json()["data"]["id"]
        if change:
            changed = await self.http.put(f"/api/tasks/{task_id}", json=change)
            assert changed.status_code == 200, changed.text
        return task_id

    async def hook(self, event: str, session_id: str, root: Path, **payload) -> dict:
        answer = await self.http.post("/api/hooks/event", json={
            "hook_event_name": event, "session_id": session_id, "cwd": str(root), **payload})
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def at_work(self, session_id: str, root: Path, tool: str = "Bash", **tool_input) -> None:
        """A session that started and made a tool call: busy now."""
        await self.hook("SessionStart", session_id, root, source="startup")
        await self.hook("PreToolUse", session_id, root, tool_name=tool, tool_input=tool_input or {"command": "true"},
                        tool_use_id=f"toolu_{session_id[-4:]}")

    async def overview(self) -> dict:
        answer = await self.http.get("/api/overview")
        assert answer.status_code == 200, answer.text
        return answer.json()


@pytest.fixture
async def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Service]:
    # The session registry, transcripts and Codex records this machine has stay out.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'overview.db'}")
    await repo.init_db()
    bus = EventBus(repo=repo)
    for name, value in (("_repository", repo), ("_event_bus", bus),
                        ("_manager", TeamManager(repository=repo, memory=MemoryStore(repository=repo))),
                        ("_hook_translator", HookTranslator(repo=repo, event_bus=bus))):
        monkeypatch.setattr(deps, name, value)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://127.0.0.1") as http:
        yield _Service(http, tmp_path)
    await close_db()


def _session_id(n: int) -> str:
    return f"0c0c0c0c-0000-4000-8000-{n:012d}"


async def test_without_projects_every_part_is_read_and_empty(service):
    answer = await service.overview()
    assert (answer["projects"], answer["sessions"], answer["sessions_complete"]) == ([], [], True)
    assert (answer["blocked"], answer["next"], answer["done"]) == ([], [], [])


async def test_without_sessions_at_work_the_tasks_are_counted(service):
    shop, _ = await service.project("shop")
    clinic, root = await service.project("clinic")
    await service.task(shop, "invoice title", status="completed")
    await service.task(shop, "checkout page", status="running")
    await service.task(shop, "refund print")
    await service.task(shop, "three cents off", status="blocked",
                       waiting_on={"kind": "user", "reason": "waiting for the October statement"})
    await service.task(clinic, "noted", status="blocked", status_note="the vendor sends a new certificate")
    # A session that ended is not at work.
    await service.at_work(_session_id(1), root)
    await service.hook("SessionEnd", _session_id(1), root, reason="other")

    answer = await service.overview()
    assert answer["sessions"] == [] and answer["sessions_complete"] is True
    counts = {row["name"]: (row["completed_7d"], row["running"], row["blocked"], row["pending"])
              for row in answer["projects"]}
    assert counts == {"shop": (1, 1, 1, 1), "clinic": (0, 0, 1, 0)}
    assert {(row["title"], row["reason"]) for row in answer["blocked"]} == {
        ("three cents off", "waiting for the October statement"), ("noted", "the vendor sends a new certificate")}
    # Counts and blocked days are the task-wall digest's.
    for project_id in (shop, clinic):
        digest = (await service.http.get(f"/api/projects/{project_id}/task-wall/digest")).json()
        row = next(row for row in answer["projects"] if row["project_id"] == project_id)
        assert (row["completed_7d"], row["running"], row["blocked"], row["pending"]) == (
            digest["closed_7d"], *(digest["by_status"][status] for status in ("running", "blocked", "pending")))
        stuck = {item["id"]: round(item["blocked_days"], 2) for item in digest["stuck"] if item["status"] == "blocked"}
        blocked = {item["id"]: item["blocked_days"] for item in answer["blocked"] if item["project_id"] == project_id}
        assert stuck == blocked
    assert [row["title"] for row in answer["next"]] == ["refund print"]
    assert [(row["title"], row["project_id"]) for row in answer["done"]] == [("invoice title", shop)]


async def test_twelve_sessions_in_three_projects(service):
    projects = [await service.project(name) for name in ("shop", "clinic", "book")]
    placed = {}
    for n in range(12):
        project_id, root = projects[n % 3]
        placed[_session_id(n)] = project_id
        if n == 4:
            await service.at_work(_session_id(n), root, "Write", file_path=str(root / "src/import/cmb.py"), content="")
        else:
            await service.at_work(_session_id(n), root)
    _, root = projects[0]
    busy = (await service.hook("SubagentStart", _session_id(0), root, agent_id="a1", agent_type="builder"))["agent_id"]
    done = (await service.hook("SubagentStart", _session_id(0), root, agent_id="a2", agent_type="builder"))["agent_id"]
    assert busy != done
    assert (await service.http.put(f"/api/agents/{done}/status", json={"status": "offline"})).status_code == 200

    answer = await service.overview()
    sessions = answer["sessions"]
    assert {row["session_id"]: row["project_id"] for row in sessions} == placed
    # Grouped in the order of the project list, the oldest session of each first.
    order = [row["project_id"] for row in answer["projects"]]
    assert [row["project_id"] for row in sessions] == sorted(placed.values(), key=order.index)
    for project_id in order:
        own = [row["started_at"] for row in sessions if row["project_id"] == project_id]
        assert own == sorted(own)
    by_id = {row["session_id"]: row for row in sessions}
    assert {row["harness"] for row in sessions} == {"claude-code"}
    assert all(row["leader_id"] and row["started_at"] for row in sessions)
    assert (by_id[_session_id(0)]["subagents_running"], by_id[_session_id(0)]["subagents_done"]) == (1, 1)
    assert (by_id[_session_id(1)]["subagents_running"], by_id[_session_id(1)]["subagents_done"]) == (0, 0)
    assert (by_id[_session_id(4)]["last_tool"], by_id[_session_id(4)]["folder"]) == ("Write", "src/import")
    assert (by_id[_session_id(5)]["last_tool"], by_id[_session_id(5)]["folder"]) == ("Bash", None)
    # Read again: the same answer comes from the database, not from what the last one built.
    again = await service.overview()
    assert again["sessions"] == sessions


@pytest.mark.parametrize("part, unread, fields", [
    ("project_totals", "projects", ("completed_7d", "running", "blocked", "pending")),
    ("latest_completed", "done", ()),
    ("backlog_by_project", "next", ()),
    ("summarize_activity", "blocked", ()),
    ("live_sessions", "sessions", ()),
], ids=["counts", "done", "next", "blocked", "sessions"])
async def test_a_part_the_service_cannot_read_is_none_not_zero(service, monkeypatch, part, unread, fields):
    shop, root = await service.project("shop")
    await service.task(shop, "refund print")
    await service.task(shop, "invoice title", status="completed")
    await service.task(shop, "three cents off", status="blocked")
    await service.at_work(_session_id(1), root)

    def broken(*_args, **_kwargs):
        raise OSError("unreadable")

    async def broken_read(*_args, **_kwargs):
        broken()

    real = getattr(overview_service, part)
    monkeypatch.setattr(overview_service, part, broken_read if inspect.iscoroutinefunction(real) else broken)
    answer = await service.overview()
    if fields:
        assert all(row[field] is None for row in answer[unread] for field in fields)
    else:
        assert answer[unread] is None
        assert all(row["pending"] == 1 for row in answer["projects"])
    if unread == "sessions":
        assert answer["sessions_complete"] is False
    others = {"done", "next", "blocked", "sessions"} - {unread}
    assert all(answer[name] for name in others), answer


async def test_lanes_that_cannot_be_read_leave_the_sessions(service, monkeypatch):
    shop, root = await service.project("shop")
    await service.at_work(_session_id(1), root)

    async def broken(*_args, **_kwargs):
        raise OSError("unreadable")

    monkeypatch.setattr(overview_service.execution_lanes, "session_work", broken)
    [session] = (await service.overview())["sessions"]
    assert session["session_id"] == _session_id(1)
    assert (session["subagents_running"], session["subagents_done"], session["last_tool"]) == (None, None, None)


async def test_finished_subagents_are_listed_from_the_members_they_are_counted_from(service):
    from aiteam.services.execution_lanes import FINISHED_LISTED

    _, root = await service.project("shop")
    session = _session_id(7)
    await service.at_work(session, root)
    finished = []
    # More than are listed, none of them with a tool call or a dispatch record to draw.
    for n in range(FINISHED_LISTED + 2):
        agent = (await service.hook("SubagentStart", session, root, agent_id=f"f{n}", agent_type="builder"))["agent_id"]
        assert (await service.http.put(f"/api/agents/{agent}/status", json={"status": "offline"})).status_code == 200
        finished.append(agent)
    await service.hook("SubagentStart", session, root, agent_id="busy", agent_type="builder")

    [row] = (await service.overview())["sessions"]
    assert (row["subagents_running"], row["subagents_done"]) == (1, len(finished))
    listed = row["subagents_finished"]
    assert len(listed) == FINISHED_LISTED and {item["agent_id"] for item in listed} <= set(finished)
    assert all(item["title"] and item["state"] in {"handed_back", "ended", "ended_unreported"} for item in listed)
    times = [item["last_active_at"] for item in listed]
    assert times == sorted(times, reverse=True)

    # Where the count's link goes: the whole session, its finished ones only. What the page is
    # answered is the list, as it comes: as many lanes as the count, these and no other.
    answer = await service.http.get("/api/execution/lanes", params={
        "session_id": session, "span": "all", "finished_only": "true", "limit": 100})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    lanes = {lane["agent_id"]: lane for lane in body["lanes"]}
    assert len(body["lanes"]) == body["totals"]["lanes_in_window"] == row["subagents_done"]
    assert set(lanes) == set(finished)
    assert {item["agent_id"]: item["title"] for item in listed} == {
        item["agent_id"]: lanes[item["agent_id"]]["title"] for item in listed}
    both = await service.http.get("/api/execution/lanes", params={
        "session_id": session, "live_only": "true", "finished_only": "true"})
    assert both.status_code == 422


async def test_the_sessions_follow_the_chosen_node_and_the_task_facts_do_not(service):
    shop, root = await service.project("shop")
    await service.task(shop, "refund print")
    await service.task(shop, "three cents off", status="blocked")
    here, there = _session_id(1), _session_id(2)
    await service.at_work(here, root)
    await service.at_work(there, root)
    repo = deps._repository
    for leader in await repo.find_agents_by_role("leader", session_ids=[there]):
        await repo.update_agent(leader.id, origin_node="studio-mac")

    async def read(**params) -> dict:
        answer = await service.http.get("/api/overview", params=params)
        assert answer.status_code == 200, answer.text
        return answer.json()

    every, studio, unrecorded = await read(), await read(origin="studio-mac"), await read(origin="")
    assert {row["session_id"]: row["origin_node"] for row in every["sessions"]} == {here: "", there: "studio-mac"}
    assert [row["session_id"] for row in studio["sessions"]] == [there]
    assert [row["session_id"] for row in unrecorded["sessions"]] == [here]
    for part in ("projects", "blocked", "next", "done"):
        assert studio[part] == unrecorded[part] == every[part], part
    too_long = await service.http.get("/api/overview", params={"origin": "x" * 65})
    assert too_long.status_code == 422


async def test_every_helper_at_work_is_listed_with_its_count_after_a_full_page_of_finished_ones(service):
    _, root = await service.project("shop")
    session = _session_id(8)
    await service.at_work(session, root)
    # A long session: a full page of the lanes (the leader and 99) went out, worked and finished first.
    for n in range(99):
        agent = (await service.hook("SubagentStart", session, root, agent_id=f"f{n}", agent_type="builder"))["agent_id"]
        await service.hook("PreToolUse", session, root, agent_id=f"f{n}", tool_name="Read",
                           tool_input={"file_path": str(root / "a.py")}, tool_use_id=f"toolu_f{n}")
        assert (await service.http.put(f"/api/agents/{agent}/status", json={"status": "offline"})).status_code == 200
    working = (await service.hook("SubagentStart", session, root, agent_id="late", agent_type="reviewer"))["agent_id"]
    await service.hook("PreToolUse", session, root, agent_id="late", tool_name="Edit",
                       tool_input={"file_path": str(root / "b.py")}, tool_use_id="toolu_late")

    first = await service.http.get("/api/execution/lanes", params={"session_id": session, "limit": 100})
    assert first.status_code == 200 and working not in {lane["agent_id"] for lane in first.json()["lanes"]}

    [row] = (await service.overview())["sessions"]
    assert (row["subagents_running"], row["subagents_done"]) == (1, 99)
    [helper] = row["subagents_working"]
    assert (helper["agent_id"], helper["state"], helper["last_tool"], helper["harness"]) == (
        working, "running", "Edit", "claude-code")
    assert helper["title"] and helper["started_at"]
