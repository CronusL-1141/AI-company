"""Real sender, HTTP hooks, and persistent tool spans across API restarts.

The API here checks the interface contract as the service does (aiteam.api.contract):
a sender of a generation it does not serve is refused with 426. The test's own failure
(503) is answered before that check, as a service that is down answers no one.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import sys
from contextlib import asynccontextmanager, closing, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from aiteam.api.contract import ContractMiddleware
from aiteam.api.deps import get_hook_translator
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.request_ledger import RequestLedger
from aiteam.api.routes import hooks
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER
from aiteam.storage import repository as repository_module
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.tool_call_events import list_tool_call_events
from tests.integration.install_box import archive

ROOT = Path(__file__).resolve().parents[2]
HOOKS = "plugin/harness/codex/hooks"
HOOK = ROOT / HOOKS / "send_event_codex.py"
SESSION = "codex-completion-test"
TOOL = "mcp__cua_repl__js"


def payload(event: str, call_id: str | None = "call-native-one") -> dict:
    value = {
        "harness": "codex", "session_id": SESSION, "hook_event_name": event,
        "tool_name": TOOL, "tool_input": {"description": call_id or "unidentified"},
        "tool_response": {"result": "observed result"}, "turn_id": "turn-native-one",
    }
    if call_id:
        value["tool_call_id"] = call_id
    return value


@pytest.fixture
async def repo(tmp_path, migrated_db):
    repository = StorageRepository(db_url=migrated_db(tmp_path / 'events.sqlite3'))
    await repository.init_db()
    team = await repository.create_team(name="completion-test", mode="coordinate")
    await repository.create_agent(
        team_id=team.id, name="team-lead", role="leader", session_id=SESSION,
        source="api", status="busy", harness="codex",
    )
    try:
        yield repository
    finally:
        await close_db()


@asynccontextmanager
async def api(repository):
    translator = HookTranslator(repo=repository, event_bus=EventBus(repository))
    app = FastAPI()
    app.dependency_overrides[get_hook_translator] = lambda: translator
    app.include_router(hooks.router)
    app.add_middleware(ContractMiddleware, ledger=RequestLedger(translator.event_bus))
    # declared: (tool_call_id, contract header) of every completion sent, oldest first.
    control = {"reject_completion": False, "completions": 0, "first_ack_delay": 0,
               "drip_replay_ack": False, "declared": []}

    @app.middleware("http")
    async def transient_failure(request, call_next):
        body = await request.json()
        delay = 0
        if body.get("hook_event_name") == "PostToolUse":
            control["completions"] += 1
            control["declared"].append((body.get("tool_call_id"), request.headers.get(CONTRACT_HEADER)))
            if control["reject_completion"]:
                return JSONResponse({"error": "temporary test failure"}, status_code=503)
            delay = control["first_ack_delay"] if control["completions"] == 1 else 0
        response = await call_next(request)
        if delay:
            await asyncio.sleep(delay)
        if body.get("_codex_completion_replay") and control["drip_replay_ack"]:
            async def paced_ack():
                for _ in range(6):
                    yield b" "
                    await asyncio.sleep(0.12)
                async for chunk in response.body_iterator:
                    yield chunk

            return StreamingResponse(paced_ack(), media_type="application/json")
        return response

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    server.capture_signals = nullcontext
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}", control
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serving, 5)
        except TimeoutError:
            serving.cancel()
            with suppress(asyncio.CancelledError):
                await serving
        listener.close()


async def send_hook(state_dir: Path, url: str, value: dict, hook: Path = HOOK) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(hook), value["hook_event_name"],
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "AITEAM_CODEX_STATE_DIR": str(state_dir),
             "AITEAM_API_URL": url, "PYTHONDONTWRITEBYTECODE": "1",
             "NO_PROXY": "127.0.0.1,localhost"},
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(json.dumps(value).encode()), 5,
        )
        assert process.returncode == 0, stderr.decode()
        assert stdout == b""
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_completion_updates_original_span_after_api_restart_and_duplicate(repo):
    async with api(repo) as (url, _), httpx.AsyncClient(base_url=url, trust_env=False) as client:
        response = await client.post("/api/hooks/event", json=payload("PreToolUse"))
        assert response.status_code == 200
        before, = await repo.list_activities_by_session(SESSION)
        assert before.status == "running"
    async with api(repo) as (url, _), httpx.AsyncClient(base_url=url, trust_env=False) as client:
        for event in ("PostToolUse", "PostToolUse", "PreToolUse"):
            response = await client.post("/api/hooks/event", json=payload(event))
            assert response.status_code == 200
        after, = await repo.list_activities_by_session(SESSION)
        assert after.id == before.id
        assert after.status == "completed"


async def test_real_sender_recovers_failed_completion_on_later_hook(repo, tmp_path):
    async with api(repo) as (url, control):
        await send_hook(tmp_path / "sender", url, payload("PreToolUse"))
        control["reject_completion"] = True
        await send_hook(tmp_path / "sender", url, payload("PostToolUse"))
        before, = await repo.list_activities_by_session(SESSION)
        assert before.status == "running"
        with sqlite3.connect(tmp_path / "sender" / "completion-outbox.sqlite3") as outbox:
            queued, = outbox.execute("SELECT payload FROM completions").fetchone()
        assert "observed result" not in queued and "tool_input" not in queued
        control["reject_completion"] = False
        await send_hook(tmp_path / "sender", url, payload("PreToolUse", "call-native-two"))
        activities = await repo.list_activities_by_session(SESSION)
        original = next(activity for activity in activities if activity.id == before.id)
        assert original.status == "completed"
        assert len(activities) == 2
        assert control["completions"] >= 2


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="installed Codex adapter requires POSIX")
async def test_trickling_replay_receipt_keeps_pending_attempt_for_later_hook(repo, tmp_path, production_limits):
    sender = tmp_path / "sender"
    outbox_path = sender / "completion-outbox.sqlite3"
    async with api(repo) as (url, control):
        await send_hook(sender, url, payload("PreToolUse"))
        control["reject_completion"] = True
        await send_hook(sender, url, payload("PostToolUse"))
        control["reject_completion"] = False
        control["drip_replay_ack"] = True

        await send_hook(sender, url, payload("PreToolUse", "retry-one"))
        original = next(activity for activity in await repo.list_activities_by_session(SESSION)
                        if activity.status == "completed")
        with sqlite3.connect(outbox_path) as outbox:
            assert outbox.execute("SELECT attempts FROM completions").fetchall() == [(2,)]

        control["drip_replay_ack"] = False
        await send_hook(sender, url, payload("PreToolUse", "retry-two"))
        assert control["completions"] == 3
        with sqlite3.connect(outbox_path) as outbox:
            assert outbox.execute("SELECT COUNT(*) FROM completions").fetchone() == (0,)
        completed = [activity for activity in await repo.list_activities_by_session(SESSION)
                     if activity.status == "completed"]
        assert [activity.id for activity in completed] == [original.id]


@pytest.mark.parametrize("harness,expected", [("codex", "running"), (None, "completed")])
async def test_missing_call_id_keeps_codex_unknown_and_cc_legacy_unchanged(repo, harness, expected):
    async with api(repo) as (url, _), httpx.AsyncClient(base_url=url, trust_env=False) as client:
        for event in ("PreToolUse", "PostToolUse"):
            body = payload(event, None)
            if harness is None:
                body.pop("harness")
            await client.post("/api/hooks/event", json=body)
    activity, = await repo.list_activities_by_session(SESSION)
    assert activity.status == expected


async def test_real_sender_lost_ack_replays_exact_tool_use_id_without_duplicate(repo, tmp_path, production_limits):
    async with api(repo) as (url, control):
        control["first_ack_delay"] = 1.7
        for event in ("PreToolUse", "PostToolUse"):
            body = payload(event)
            body["tool_use_id"] = body.pop("tool_call_id")
            await send_hook(tmp_path / "sender", url, body)
        activity, = await repo.list_activities_by_session(SESSION)
        assert control["completions"] == 1
        await send_hook(tmp_path / "sender", url, payload("PreToolUse", "later-hook"))
        assert activity.status == "completed"
        assert activity.output_summary == "{'result': 'observed result'}"
        assert control["completions"] == 2
        with sqlite3.connect(tmp_path / "sender" / "completion-outbox.sqlite3") as outbox:
            assert outbox.execute("SELECT COUNT(*) FROM completions").fetchone() == (0,)


async def test_primary_retains_one_second_headroom_and_does_not_retry_itself(repo, tmp_path):
    async with api(repo) as (url, control):
        control["first_ack_delay"] = 1.0
        await send_hook(tmp_path / "sender", url, payload("PreToolUse"))
        await send_hook(tmp_path / "sender", url, payload("PostToolUse"))
        assert control["completions"] == 1
        with sqlite3.connect(tmp_path / "sender" / "completion-outbox.sqlite3") as outbox:
            assert outbox.execute("SELECT COUNT(*) FROM completions").fetchone() == (0,)
        control["reject_completion"] = True
        await send_hook(tmp_path / "sender", url, payload("PostToolUse", "deferred"))
        assert control["completions"] == 2
        with sqlite3.connect(tmp_path / "sender" / "completion-outbox.sqlite3") as outbox:
            assert outbox.execute("SELECT attempts FROM completions").fetchall() == [(1,)]


async def test_delayed_replay_preserves_observation_not_fabricated_duration(repo, tmp_path, monkeypatch):
    async with api(repo) as (url, control):
        await send_hook(tmp_path / "sender", url, payload("PreToolUse"))
        before, = await repo.list_activities_by_session(SESSION)
        control["reject_completion"] = True
        await send_hook(tmp_path / "sender", url, payload("PostToolUse"))
        with sqlite3.connect(tmp_path / "sender" / "completion-outbox.sqlite3") as outbox:
            encoded, = outbox.execute("SELECT payload FROM completions").fetchone()
        original_observation = json.loads(encoded)["_codex_completion_observed_at"]
        observed_at = datetime.fromisoformat(original_observation)
        assert observed_at.tzinfo is not None and observed_at <= datetime.now(UTC)
        delayed_receive = datetime.now(UTC) + timedelta(minutes=5)
        monkeypatch.setattr(repository_module, "utc_now", lambda: delayed_receive)
        control["reject_completion"] = False
        await send_hook(tmp_path / "sender", url, payload("PreToolUse", "later-hook"))
        activity = next(item for item in await repo.list_activities_by_session(SESSION)
                        if item.id == before.id)
        assert activity.status == "completed"
        assert activity.duration_ms is None
        # The end recorded, and listed on the activity page, is the validated
        # observation the sender kept, not the delayed arrival.
        assert activity.ended_at == observed_at
        completion, = await list_tool_call_events(repo.db_url, types={"cc.tool_complete"}, limit=10)
        assert completion.timestamp == observed_at


def _hooks_of_generation(directory: Path, contract: int) -> Path:
    """This tree's Codex hooks at *directory*, speaking interface contract *contract*:
    the sender of an installation of another generation."""
    hooks = directory / HOOKS
    shutil.copytree(ROOT / HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    core = hooks / "hook_core.py"
    text = core.read_text(encoding="utf-8")
    assert text.count(f"\nAPI_CONTRACT = {API_CONTRACT}\n") == 1
    core.write_text(text.replace(f"\nAPI_CONTRACT = {API_CONTRACT}\n", f"\nAPI_CONTRACT = {contract}\n"),
                    encoding="utf-8")
    return hooks / "send_event_codex.py"


def _pending(state_dir: Path) -> list[tuple[str, int]]:
    with closing(sqlite3.connect(state_dir / "completion-outbox.sqlite3")) as outbox:
        return [(json.loads(payload)["tool_call_id"], attempts) for payload, attempts
                in outbox.execute("SELECT payload, attempts FROM completions ORDER BY created_at")]


def _status(activities, call_id: str) -> str:
    status, = [activity.status for activity in activities if call_id in activity.input_summary]
    return status


async def test_an_updated_hook_delivers_what_the_release_queued(repo, tmp_path):
    """Recheck of batch 3, Leader's decision. v1.18.2 queues a completion while the service
    is down; then the installation is updated, and the release's hook never runs again. The
    updated hook delivers the record as the release sent it, without a contract header
    (served as undeclared, design 4.6), and the completion is in the database."""
    sender = tmp_path / "sender"
    released = archive("v1.18.2", tmp_path / "v1.18.2", HOOKS) / HOOKS / "send_event_codex.py"
    async with api(repo) as (url, control):
        await send_hook(sender, url, payload("PreToolUse", "released-one"), released)
        control["reject_completion"] = True
        await send_hook(sender, url, payload("PostToolUse", "released-one"), released)
        assert _pending(sender) == [("released-one", 1)]
        control["reject_completion"] = False
        await send_hook(sender, url, payload("PreToolUse", "updated-one"))
        assert _pending(sender) == []
    assert control["declared"] == [("released-one", None), ("released-one", None)]
    assert _status(await repo.list_activities_by_session(SESSION), "released-one") == "completed"


async def test_a_record_of_a_refused_generation_stays_queued(repo, tmp_path):
    """Recheck of batch 3, Leader's decision. A hook a generation newer than the service
    queues a completion while the service is down. This tree's hook replays it declaring
    that generation, and the service refuses it (426): it does not take that generation.
    The record stays queued and is never sent as another generation."""
    sender = tmp_path / "sender"
    newer = _hooks_of_generation(tmp_path / "newer", API_CONTRACT + 1)
    async with api(repo) as (url, control):
        control["reject_completion"] = True
        await send_hook(sender, url, payload("PostToolUse", "newer-one"), newer)
        control["reject_completion"] = False
        await send_hook(sender, url, payload("PreToolUse", "current-one"))
        assert _pending(sender) == [("newer-one", 2)]
    newer_contract = str(API_CONTRACT + 1)
    assert control["declared"] == [("newer-one", newer_contract), ("newer-one", newer_contract)]


async def test_a_refusal_settles_only_the_refused_generations_record(repo, tmp_path):
    """Recheck of batch 3 (P1). This tree's hook queues a completion while the service is
    down; a hook a generation newer than the service sees the same call and is refused for
    it (426). The refusal is of the newer contract: the record this generation queued stays,
    with its attempts. The newer hook's next refused completion leaves (its own), and its
    replay delivers this generation's record declaring this generation."""
    sender = tmp_path / "sender"
    newer = _hooks_of_generation(tmp_path / "newer", API_CONTRACT + 1)
    async with api(repo) as (url, control):
        await send_hook(sender, url, payload("PreToolUse", "shared-one"))
        control["reject_completion"] = True
        await send_hook(sender, url, payload("PostToolUse", "shared-one"))
        control["reject_completion"] = False
        await send_hook(sender, url, payload("PostToolUse", "shared-one"), newer)
        assert _pending(sender) == [("shared-one", 1)]
        await send_hook(sender, url, payload("PostToolUse", "newer-two"), newer)
        assert _pending(sender) == []
    current, newer_contract = str(API_CONTRACT), str(API_CONTRACT + 1)
    assert control["declared"] == [("shared-one", current), ("shared-one", newer_contract),
                                   ("newer-two", newer_contract), ("shared-one", current)]
    assert _status(await repo.list_activities_by_session(SESSION), "shared-one") == "completed"
