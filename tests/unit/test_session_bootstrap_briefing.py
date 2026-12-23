"""Registered-project brief emitted by the SessionStart hook.

Pins three things:
- the brief has no pending-decision section any more: pending decisions reach a
  session as a notice line (E08, docs/session-brief-slim-design.md §10.5); the
  route's real_only filter and the server's decision rule stay one answer, and
  the permission-denied hook files no briefing;
- the protocol lines carry the rules that hold for every session (memo cadence,
  three failures, who decides); the Top5 block is gone;
- retired outputs stay retired: the teams-dir cleanup notice, the permanent
  member dispatch guide, and the sub-agent marker sweep.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import aiteam.hooks.permission_denied_recovery as pdr
import aiteam.hooks.session_bootstrap as sb
from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "22222222-2222-4222-8222-222222222222"


@pytest.fixture()
def api(migrated_db_url):
    repo = StorageRepository(db_url=migrated_db_url)
    asyncio.get_event_loop().run_until_complete(repo.init_db())
    memory = MemoryStore(repository=repo)
    deps._repository = repo
    deps._memory_store = memory
    deps._event_bus = EventBus(repo=repo)
    deps._manager = TeamManager(repository=repo, memory=memory)
    app = create_app()

    @asynccontextmanager
    async def _no_lifespan(app):
        yield

    app.router.lifespan_context = _no_lifespan
    yield TestClient(app, base_url="http://127.0.0.1")
    asyncio.get_event_loop().run_until_complete(close_db())
    deps._repository = None
    deps._memory_store = None
    deps._event_bus = None
    deps._manager = None


def _registered_briefing(monkeypatch) -> str:
    """The whole brief of a start in a registered project without counts or memories."""
    notice = sys.modules["user_notice"]
    return sb.brief_text(notice, sb._Place("/tmp/registered", PROJECT, "", False), notice.WHOLE, [], None,
                         source="startup")


def _briefing_matrix():
    from itertools import product

    from aiteam.types import LeaderBriefing

    titles = ("keep the legacy DB?", "Agent denied: Bash", "note: Agent denied: later", "agent denied: lower")
    tag_sets = ([], ["auto:permission-denied"], ["auto:permission-denied", "x"], ["manual"])
    projects = ("", PROJECT, OTHER_PROJECT)
    statuses = ("pending", "resolved", "expired", "dismissed")
    return [
        LeaderBriefing(id=f"b{index}", title=title, tags=list(tags), project_id=project, status=status)
        for index, (title, tags, project, status) in enumerate(product(titles, tag_sets, projects, statuses))
    ]


def test_real_only_route_matches_the_decision_rule(api):
    """The route with real_only=true returns exactly what the server's decision rule keeps."""
    from aiteam.services.notices.detectors.decisions import is_real_pending

    pending = [item for item in _briefing_matrix() if item.status == "pending"]
    for item in pending:
        body = {"title": item.title, "tags": item.tags, "project_id": item.project_id, "urgency": "low"}
        assert api.post("/api/leader-briefings", json=body).status_code == 200
    raw = api.get("/api/leader-briefings?status=pending").json()
    real = api.get("/api/leader-briefings?status=pending&real_only=true").json()
    shape = lambda rows: sorted((row["title"], tuple(row["tags"]), row["project_id"]) for row in rows)  # noqa: E731
    kept = [item.model_dump(mode="json") for item in pending if is_real_pending(item)]
    assert shape(real["items"]) == shape(kept) and kept
    assert len(real["items"]) < len(raw["items"])


def test_permission_denied_hook_files_no_pending_item(api, monkeypatch, capsys):
    """A denial is an event, not a decision for the user: the real hook files no briefing."""
    def _post_json(url, payload, timeout=None):
        if url.endswith("/api/leader-briefings"):
            return api.post("/api/leader-briefings", json=payload).json()
        return None

    monkeypatch.setattr(pdr, "_post_json", _post_json)
    # The hook also reports the event, to the API it resolved at import: a refused port, never
    # an API the shell points at.
    monkeypatch.setattr(pdr, "_API_BASE", "http://127.0.0.1:9")
    for tool, tool_input in (("Bash", {"command": "ls /private"}), ("Write", {"file_path": "/etc/hosts"})):
        payload = {"session_id": "s-denied", "tool_name": tool, "tool_input": tool_input,
                   "reason": "path is outside the project"}
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        with pytest.raises(SystemExit):
            pdr.main()
    capsys.readouterr()
    assert api.get("/api/leader-briefings").json()["items"] == []


def test_protocol_lines_carry_the_rules_every_session_keeps(monkeypatch):
    out = _registered_briefing(monkeypatch)
    protocol, on_demand = out.split("\n")[:2]
    assert protocol.startswith("[AI Team OS] 协议：有可交接进展用 task_memo_add 回写任务")
    for rule in ("report_save", "同一方法失败 3 次换思路或上报", "战术自己定，项目方向与重大架构请示用户"):
        assert rule in protocol, rule
    assert "task_list_project" in on_demand and "/os-help" in on_demand
    # The dispatch rules come with the first dispatch (aiteam.api.cc_tool_guard), not with the start.
    for retired in ("Leader核心规则", "几次工具调用能做完的自己做", "/loop", "/api/system/rules"):
        assert retired not in out, retired
    assert "team_name" not in out
    assert "每2个操作" not in out
    assert "Leader简报" not in out, "pending decisions come as a notice line (E08)"


def test_teams_dir_cleanup_notice_is_retired(tmp_path, monkeypatch):
    teams = tmp_path / ".claude" / "teams"
    for i in range(12):
        (teams / f"session-{i}").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    out = _registered_briefing(monkeypatch)
    assert "团队目录" not in out
    assert "rm -rf" not in out


def test_permanent_member_guide_is_retired(tmp_path, monkeypatch):
    (tmp_path / "team-defaults.json").write_text(json.dumps({
        "auto_create_team": True,
        "permanent_members": [{"name": "qa-observer", "role": "qa", "enabled": True}],
    }), encoding="utf-8")
    monkeypatch.setattr(sb, "CONFIG_DIR", tmp_path, raising=False)
    out = _registered_briefing(monkeypatch)
    assert "常驻成员派发指引" not in out
    assert "qa-observer" not in out


def test_session_start_leaves_subagent_markers_alone(tmp_path):
    """Nothing writes these markers any more, so the hook must not sweep that dir either."""
    marker = tmp_path / ".claude" / "data" / "ai-team-os" / "subagent_sessions" / "old-session"
    marker.parent.mkdir(parents=True)
    marker.touch()
    stale = time.time() - 3 * 24 * 3600
    os.utime(marker, (stale, stale))
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env.update(HOME=str(tmp_path), AITEAM_API_URL="http://127.0.0.1:9")
    proc = subprocess.run(
        [sys.executable, sb.__file__], input=b'{"session_id": "s1", "source": "startup"}',
        capture_output=True, cwd=str(tmp_path), env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    line = json.loads(proc.stdout.decode("utf-8"))["systemMessage"]
    assert line.startswith("[AI Team OS] ")
    assert "OS 服务正在启动" in line or "OS service is starting" in line
    assert marker.exists()
