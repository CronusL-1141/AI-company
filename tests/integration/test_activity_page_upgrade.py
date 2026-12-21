"""The activity page across the upgrade that stopped storing tool events (task c1ab91a7).

One session's hook events are handled by the tagged release (v1.19.0), then by this
version, then by the release again (a rollback), then by this version again. An
event handled whose answer never came back is sent again (redelivered) to the next
version, once each way. The activity page must list what it lists when the release
handled all of it: the same events in the same order, every field the same but the
event id and time, page by page, with the same pages offering more.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest

import aiteam

ROOT = Path(__file__).resolve().parents[2]
SESSION = "11111111-2222-4333-8444-555555555555"
STRAY = "99999999-2222-4333-8444-555555555555"
THREAD = "22222222-3333-4444-8555-666666666666"
SUBAGENT = "a1b2c3d4e5f6a7b8c"
MEMBER = "f0e1d2c3b4a5968778"
# The activity page's Claude Code filter (a type prefix), and each tool event type. The
# unfiltered page differs by design: this version writes fewer agent updates.
TYPES = ("cc.", "cc.tool_use", "cc.tool_complete", "cc.tool_failed")

# Runs under either version: takes the database over, handles the hook events given,
# and prints the activity page as it lists it, by each filter in TYPES, at
# every page size up to one past all it has.
DRIVE = """
import asyncio, json, sys
import httpx
from aiteam.api import app as app_module, debug_log, deps
from aiteam.api import event_bus as event_bus_module
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.ws.manager import ConnectionManager
from aiteam.storage.repository import StorageRepository

async def main(url, cwd, steps):
    debug_log.setup_debug_log = lambda: None
    app_module._get_mcp_http_app = lambda: None
    event_bus_module.ws_manager = ConnectionManager()
    event_bus_module.cfg.SLACK_WEBHOOK_URL = ""
    app = app_module.create_app()
    repo = StorageRepository(db_url=url)
    await repo.init_db()
    bus = EventBus(repo=repo)
    translator = HookTranslator(repo=repo, event_bus=bus)
    app.dependency_overrides.update({deps.get_repository: lambda: repo, deps.get_event_bus: lambda: bus,
                                     deps.get_hook_translator: lambda: translator})
    deps._repository, deps._event_bus, deps._hook_translator = repo, bus, translator
    if not await repo.list_projects():
        project = await repo.create_project(name="upgrade", root_path=cwd)
        team = await repo.create_team(name="codex-thread", mode="coordinate", project_id=project.id)
        await repo.create_agent(team_id=team.id, name="team-lead", role="leader", session_id=sys.argv[4],
                                source="api", status="busy", harness="codex", project_id=project.id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        for step in json.loads(steps):
            answer = await client.post("/api/hooks/event", json=step)
            assert answer.status_code == 200, answer.text
        pages = {}
        for kind in json.loads(sys.argv[5]):
            by = {"tool_calls": "true", ("type_prefix" if kind.endswith(".") else "type"): kind}
            listed = (await client.get("/api/events", params={**by, "limit": 200})).json()["data"]
            pages[kind] = [(await client.get("/api/events", params={**by, "limit": size})).json()["data"]
                           for size in range(1, len(listed) + 2)]
    print(json.dumps(pages))

asyncio.run(main(*sys.argv[1:4]))
"""


def _released(directory: Path) -> Path:
    archive = subprocess.run(["git", "archive", "v1.19.0", "src/aiteam"], cwd=ROOT, capture_output=True, timeout=30)
    if archive.returncode != 0:
        if "not a valid object name" in archive.stderr.decode(errors="replace"):
            pytest.skip("v1.19.0 tag unavailable in this checkout")
        pytest.fail(archive.stderr.decode(errors="replace"), pytrace=False)
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as files:
        files.extractall(directory, filter="data")
    (directory / "plugin").symlink_to(ROOT / "plugin")
    return directory / "src"


def _pages(source: Path, database: Path, cwd: Path, steps: list[dict]) -> dict[str, list[list[dict]]]:
    """The activity page once ``source`` has handled ``steps``: by type filter, the page
    at each size from one up."""
    done = subprocess.run(
        [sys.executable, "-c", DRIVE, f"sqlite+aiosqlite:///{database}", str(cwd), json.dumps(steps), THREAD,
         json.dumps(TYPES)],
        env={**os.environ, "PYTHONPATH": str(source), "AITEAM_DIAGNOSTICS_ENABLED": "0"},
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-4000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def _cc(event: str, call: str | None, marker: str, cwd: Path, *, session: str = SESSION, **extra) -> dict:
    payload = {"hook_event_name": event, "session_id": session, "cwd": str(cwd), "tool_name": "Bash",
               "tool_use_id": call, "tool_input": {"command": f"echo {marker}", "description": marker}, **extra}
    if event == "PostToolUse":
        payload.setdefault("tool_response", {"stdout": f"done {marker}"})
    return {key: value for key, value in payload.items() if value is not None}


def _call(call: str | None, marker: str, cwd: Path, *, error: str | None = None, **extra) -> list[dict]:
    end = (_cc("PostToolUse", call, marker, cwd, **extra) if error is None
           else _cc("PostToolUseFailure", call, marker, cwd, error=error, **extra))
    return [_cc("PreToolUse", call, marker, cwd, **extra), end]


def _codex(event: str, call: str, cwd: Path, **extra) -> dict:
    payload = {"hook_event_name": event, "harness": "codex", "session_id": THREAD, "cwd": str(cwd),
               "tool_name": "Bash", "tool_call_id": call, "turn_id": "turn-1",
               "tool_input": {"command": f"echo {call}"}, **extra}
    if event == "PostToolUse":
        payload["tool_response"] = {"stdout": f"done {call}"}
    return payload


def _redelivered(step: dict) -> dict:
    """A hook event sent again because the answer to it never came back."""
    return {**step, "_hook_replay": {"attempt": 2}}  # sent again just now


def _steps(cwd: Path, elsewhere: Path) -> list[list[dict]]:
    """The hook events each version handles in turn: the release, this version, the
    release, this version. Calls start under one and end under the next; an end whose
    answer was lost is redelivered to the next version, a Claude Code and a Codex one
    each way; calls whose start never came, a Workflow member's and a sub-agent's."""
    sub = {"agent_id": SUBAGENT, "agent_type": "builder"}
    member = {"agent_id": MEMBER, "agent_type": "workflow-subagent",
              "agent_transcript_path": f"/p/{SESSION}/subagents/workflows/wf_0a1b2c3d4e/agent-{MEMBER}.jsonl"}
    up_cc, up_codex = _cc("PostToolUse", "toolu_up", "mk-up", cwd), _codex("PostToolUse", "call_up", cwd)
    down_cc, down_codex = _cc("PostToolUse", "toolu_down", "mk-down", cwd), _codex("PostToolUse", "call_down", cwd)
    return [[
        {"hook_event_name": "SessionStart", "session_id": SESSION, "cwd": str(cwd), "source": "resume"},
        *_call("toolu_ok", "mk-ok", cwd),
        {"hook_event_name": "SubagentStart", "session_id": SESSION, "cwd": str(cwd), **sub},
        {"hook_event_name": "SubagentStart", "session_id": SESSION, "cwd": str(cwd), **member},
        *_call("toolu_sub", "mk-sub", cwd, **sub),
        *_call("toolu_bad", "mk-bad", cwd, error="exit 2"),
        *_call("toolu_esc", "mk-esc", cwd, error="user pressed esc", is_interrupt=True),
        *_call(None, "mk-noid", cwd),
        *_call("toolu_stray", "mk-stray", elsewhere, session=STRAY),
        _cc("PreToolUse", "toolu_wf_up", "mk-wf-up", cwd, **member),
        _cc("PreToolUse", "toolu_up", "mk-up", cwd),
        _codex("PreToolUse", "call_a", cwd), _codex("PostToolUse", "call_a", cwd),
        _codex("PreToolUse", "call_up", cwd),
        _cc("PostToolUse", "toolu_lone_old", "mk-lone-old", cwd, **sub),
    ], [
        _cc("PostToolUse", "toolu_wf_up", "mk-wf-up", cwd, **member),
        up_cc, up_codex,
        _codex("PreToolUse", "call_c", cwd),
        _codex("PostToolUse", "call_c", cwd, _codex_completion_replay=True,
               _codex_completion_observed_at=datetime.now(UTC).isoformat()),
        _cc("PreToolUse", "toolu_wf_down", "mk-wf-down", cwd, **member),
        _cc("PreToolUse", "toolu_down", "mk-down", cwd),
        _codex("PreToolUse", "call_down", cwd),
        _cc("PostToolUse", "toolu_lone_new", "mk-lone-new", cwd, **member),
        _codex("PostToolUse", "call_lone", cwd),
    ], [
        _redelivered(up_cc), _redelivered(up_codex),
        _cc("PostToolUse", "toolu_wf_down", "mk-wf-down", cwd, **member),
        down_cc, down_codex,
        *_call("toolu_back", "mk-back", cwd, error="exit 1"),
    ], [
        _redelivered(down_cc), _redelivered(down_codex),
        *_call("toolu_new", "mk-new", cwd),
        _cc("PostToolUse", "toolu_last", "mk-last", cwd),
    ]]


def _seen(pages: dict[str, list[list[dict]]]) -> dict[str, list[list[dict]]]:
    """The pages as the activity page shows them, but for what differs from run to run:
    an event's id, and when it happened and when a redelivered one was first sent. Its
    place in the list and everything else do not."""
    def shown(event: dict) -> dict:
        data = event["data"]
        if "hook_replay" in data:
            data = {**data, "hook_replay": {**data["hook_replay"], "origin_at": "<time>"}}
        return {**{key: value for key, value in event.items() if key not in ("id", "timestamp")}, "data": data}

    return {kind: [[shown(event) for event in page] for page in by_size] for kind, by_size in pages.items()}


def _more_offered(pages: dict[str, list[list[dict]]]) -> dict[str, list[bool]]:
    """Whether the activity page offers older events at each page size (EventFeed)."""
    return {kind: [len(page) >= size for size, page in enumerate(by_size, start=1)]
            for kind, by_size in pages.items()}


def test_the_activity_page_lists_across_upgrade_and_rollback_what_the_release_lists(tmp_path):
    cwd, elsewhere = tmp_path / "project", tmp_path / "unregistered"
    cwd.mkdir()
    elsewhere.mkdir()
    released, current = _released(tmp_path / "v1.19.0"), Path(aiteam.__file__).resolve().parents[1]
    steps = _steps(cwd, elsewhere)
    for handled in steps:
        expected = _pages(released, tmp_path / "release.db", cwd, handled)
    for source, handled in zip([released, current, released, current], steps, strict=True):
        listed = _pages(source, tmp_path / "upgraded.db", cwd, handled)

    # Every event at its place (an end listed at its start's time would move it), and
    # every field the same, page by page
    assert _seen(listed) == _seen(expected)
    assert _more_offered(listed) == _more_offered(expected)
