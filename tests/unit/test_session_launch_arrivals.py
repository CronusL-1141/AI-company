"""A host's hook relates the opened window to its session and its roster entry."""

import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from testlib import use_home

from aiteam.api import codex_views, codex_windows, deps, event_bus, launch_arrivals
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.routes import channel_identities, hooks, notices, session_launch
from aiteam.api.session_launch import files, settings, windows
from aiteam.api.ws.manager import ConnectionManager
from aiteam.clock import utc_now
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import HarnessId, SessionLaunch


@pytest.fixture
async def arrivals(tmp_path, monkeypatch, migrated_db):
    # The complete hook and roster routes run over an isolated database and home.
    home = tmp_path / "home"
    (home / ".aiteam").mkdir(parents=True)
    use_home(monkeypatch, home)
    monkeypatch.setattr(codex_views, "snapshot", lambda **_: codex_windows.WindowSnapshot({}, True))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AITEAM_HOOK_RAW_DUMP", raising=False)
    monkeypatch.setattr(event_bus, "ws_manager", ConnectionManager())
    monkeypatch.setattr(event_bus.cfg, "SLACK_WEBHOOK_URL", "")
    db_url = migrated_db(tmp_path / 'os.db')
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    cwd = (tmp_path / "project").resolve()
    cwd.mkdir()
    project = await repo.create_project(name="launch-test", root_path=str(cwd))
    translator = HookTranslator(repo, event_bus.EventBus(repo))
    app = FastAPI()
    monkeypatch.setattr(deps, "_hook_translator", translator)
    for router in (hooks.router, channel_identities.router, notices.router, session_launch.router):
        app.include_router(router)
    app.dependency_overrides[deps.get_repository] = lambda: repo
    app.dependency_overrides[deps.get_hook_translator] = lambda: translator
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False,
        ) as client:
            yield client, repo, project
    finally:
        await translator.drain(5)
        await get_engine(db_url).dispose()


async def test_claude_start_reads_preselected_session_from_a_persisted_launch(arrivals):
    client, repo, project = arrivals
    session_id = str(uuid4())
    launch = SessionLaunch(
        host="claude_code", cwd=project.root_path, project_id=project.id, session_id=session_id,
        source="claude", source_name="initiator", prompt="first message only the launch view may read", status="opened",
    )
    # Given a launch and its startup files already on disk before API startup.
    folder = await files.prepare_files(launch, "en")
    assert folder.is_dir()
    await SessionLaunchStore(repo.db_url).create(launch)
    await launch_arrivals.start(repo)

    # When the preselected session starts and its hook is redelivered.
    payload = {"hook_event_name": "SessionStart", "session_id": session_id, "cwd": project.root_path}
    for _ in range(2):
        response = await client.post("/api/hooks/event", json=payload)
        assert response.status_code == 200, response.text

    # Then a separate roster read identifies the launch without carrying the first message.
    response = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["items"]
    assert len(rows) == 1 and rows[0]["base_name"]
    assert rows[0]["launch"] == {"id": launch.id, "source": "claude", "source_name": "initiator"}
    assert launch.prompt not in response.text
    assert not folder.exists()


def _codex_metadata(launch_id, session_id, *, child=None, source_kind="cli"):
    return {
        "launch_id": launch_id, "codex_observation": {
            "version": 1, "actor_id": child or session_id, "root_session_id": session_id,
            "parent_thread_id": session_id if child else None, "source_kind": "subagent" if child else source_kind,
            "agent_name": "child" if child else "Codex Leader", "agent_role": "", "model": "",
            "transcript_path": "", "cli_version": "",
        },
    }


async def test_codex_prompt_resolves_cwd_and_binds_once_through_existing_notice_request(
    arrivals, monkeypatch, tmp_path,
):
    client, repo, project = arrivals
    cleanup = AsyncMock()
    monkeypatch.setattr("aiteam.api.session_launch.files.cleanup_launch", cleanup)
    store = SessionLaunchStore(repo.db_url)
    await launch_arrivals.start(repo)
    launch = await store.create(SessionLaunch(
        host="codex", cwd=project.root_path, project_id=project.id, source="local",
        prompt="first message only the launch view may read", status="unknown",
    ))
    launch_arrivals.note_pending()
    cwd = Path(project.root_path)
    alias = cwd / ".." / cwd.name
    session_id = str(uuid4())

    async def prompt(session, *, cwd=alias, marker=launch.id, source_kind="cli"):
        response = await client.post("/api/notices/pending", json={
            "host": "codex", "event": "UserPromptSubmit", "session_id": session, "cwd": str(cwd),
            "codex_launch": _codex_metadata(marker, session, source_kind=source_kind),
        })
        assert response.status_code == 200, response.text
        assert await deps.get_hook_translator().drain(5)

    # An inherited marker in a child, one-off thread, or elsewhere cannot claim the launch.
    response = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "harness": "codex", "session_id": session_id,
        "agent_id": str(uuid4()), "cwd": project.root_path, "launch_id": launch.id,
    })
    assert response.status_code == 200, response.text
    await prompt(session_id, cwd=tmp_path)
    await prompt(session_id, marker=launch.id.upper())
    await prompt(session_id, source_kind="exec")
    assert (await store.get(launch.id)).status == "unknown"
    cleanup.assert_not_awaited()

    # A genuine child observation carrying its root id cannot claim the launch either.
    child_id = str(uuid4())
    response = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "harness": "codex", "session_id": session_id,
        "agent_id": child_id, "cwd": project.root_path, **_codex_metadata(launch.id, session_id, child=child_id),
    })
    assert response.status_code == 200, response.text
    assert (await store.get(launch.id)).status == "unknown"

    # A user's first prompt can recover a missed opening hook, then the marker is spent.
    await prompt(session_id)
    saved = await store.get(launch.id)
    assert saved.status == "arrived" and saved.session_id == session_id and saved.arrived_at is not None
    await prompt(str(uuid4()))
    assert await store.get(launch.id) == saved
    cleanup.assert_awaited_once_with(launch.id)

    # A persisted arrival cannot tell us whether the terminal is still open.
    owner = codex_windows.WindowTarget(session_id, 51, 42.0, "standalone", cwd, tmp_path, None)
    display = codex_windows.CodexWindow(
        "fixture", owner.pid, 42.0, session_id, cwd, tmp_path, "terminal", "standalone", "thread",
        launch_id=launch.id,
    )
    monkeypatch.setattr(codex_views, "snapshot", lambda **_: codex_windows.WindowSnapshot(
        {session_id: (owner,)}, True, windows=(display,)))
    response = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["items"]
    assert len(rows) == 1 and rows[0]["base_name"] and rows[0]["presence"] == "present"
    assert rows[0]["launch"] == {"id": launch.id, "source": "local", "source_name": ""}
    assert rows[0]["codex_window"]["source"] == "os"
    assert launch.prompt not in response.text


async def test_no_pending_launch_skips_store_queries_for_ordinary_session_start(arrivals, monkeypatch):
    client, repo, project = arrivals
    await launch_arrivals.start(repo)
    has_pending, bind = AsyncMock(), AsyncMock()
    monkeypatch.setattr(SessionLaunchStore, "has_pending", has_pending)
    monkeypatch.setattr(SessionLaunchStore, "bind", bind)
    response = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "session_id": str(uuid4()), "cwd": project.root_path,
    })
    assert response.status_code == 200, response.text
    has_pending.assert_not_awaited()
    bind.assert_not_awaited()
    roster = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    assert roster.status_code == 200, roster.text
    rows = roster.json()["data"]["items"]
    assert len(rows) == 1 and rows[0]["base_name"] and "launch" not in rows[0]


async def test_codex_session_start_binds_its_interactive_root(arrivals, monkeypatch):
    client, repo, project = arrivals
    cleanup = AsyncMock()
    monkeypatch.setattr(files, "cleanup_launch", cleanup)
    store = SessionLaunchStore(repo.db_url)
    launch = await store.create(SessionLaunch(
        host="codex", cwd=project.root_path, project_id=project.id, prompt="hello", status="manual",
    ))
    await launch_arrivals.start(repo)
    session_id = str(uuid4())
    response = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "harness": "codex", "session_id": session_id,
        "cwd": project.root_path, **_codex_metadata(launch.id, session_id),
    })
    assert response.status_code == 200 and response.json()["status"] == "recorded"
    assert (await store.get(launch.id)).session_id == session_id
    cleanup.assert_awaited_once_with(launch.id)


async def test_aliased_project_root_and_long_cwd_can_check_in(arrivals, tmp_path):
    client, repo, _ = arrivals
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "registered"
    alias.symlink_to(real, target_is_directory=True)
    project = await repo.create_project(name="registered through an alias", root_path=str(alias))
    cwd = real
    for _ in range(6):
        cwd = cwd / ("n" * 84)
    cwd.mkdir(parents=True)
    launch = SessionLaunch(host="claude_code", project_id=project.id, cwd=str(cwd.resolve()),
                           prompt="hello", session_id=str(uuid4()), status="opened")
    store = SessionLaunchStore(repo.db_url)
    await store.create(launch)
    await launch_arrivals.start(repo)
    response = await client.post("/api/hooks/event", json={
        "hook_event_name": "SessionStart", "session_id": launch.session_id, "cwd": launch.cwd,
    })
    assert response.status_code == 200, response.text
    assert (await store.get(launch.id)).status == "arrived"
    roster = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    rows = roster.json()["data"]["items"]
    assert len(rows) == 1 and rows[0]["launch"]["id"] == launch.id


async def test_prompt_notice_does_not_wait_on_codex_identity_lock(arrivals):
    client, repo, project = arrivals
    launch = SessionLaunch(host="codex", project_id=project.id, cwd=project.root_path,
                           prompt="hello", status="opened")
    store = SessionLaunchStore(repo.db_url)
    await store.create(launch)
    await launch_arrivals.start(repo)
    session_id = str(uuid4())
    translator = deps.get_hook_translator()
    async with translator._codex_identity_lock(session_id):
        async with asyncio.timeout(2):
            response = await client.post("/api/notices/pending", json={
                "host": "codex", "event": "UserPromptSubmit", "session_id": session_id,
                "cwd": project.root_path, "codex_launch": _codex_metadata(launch.id, session_id),
            })
            assert response.status_code == 200
    assert await translator.drain(5)
    assert (await store.get(launch.id)).session_id == session_id
    roster = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    assert roster.json()["data"]["items"][0]["launch"]["id"] == launch.id


@pytest.mark.skipif(os.name != "posix", reason="Only Unix has a manual launch script")
@pytest.mark.parametrize("host", ["codex", "claude_code"])
async def test_manual_launch_round_trip_through_a_standin_host(arrivals, tmp_path, monkeypatch, host):
    client, repo, project = arrivals
    await launch_arrivals.start(repo)
    monkeypatch.setattr(settings, "_unavailable", None)
    monkeypatch.setattr(settings, "_enabled", True)
    observed = tmp_path / "argv.json"
    bin_directory = tmp_path / "test host"
    bin_directory.mkdir()
    standin = bin_directory / ("codex" if host == "codex" else "claude")
    standin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--no-daemon')\n"
        "else:\n"
        "    payload = [os.getcwd(), sys.argv[1:], os.environ.get('AITEAM_LAUNCH_ID')]\n"
        f"    Path({str(observed)!r}).write_text(json.dumps(payload))\n",
        encoding="utf-8",
    )
    standin.chmod(0o700)
    monkeypatch.setattr(windows, "_find_orca", lambda: None)
    monkeypatch.setattr(windows, "_find_open", lambda: None)
    monkeypatch.setenv("PATH", str(bin_directory))
    monkeypatch.setattr(windows.executables, "PATH_EXTRA_DIRS", ())
    monkeypatch.setattr(windows.executables, "CODEX_APPLICATION_DIRS", ())
    monkeypatch.setattr(windows, "_run", AsyncMock(side_effect=AssertionError("no window commands")))
    prompt = "-line one\n\t'字面' $(echo unchanged)\n\n"
    result = await client.post("/api/session-launches", json={
        "host": host, "cwd": project.root_path, "prompt": prompt,
    }, headers={"X-Aiteam-Launch-Caller": "mcp"})
    assert result.status_code == 200, result.text
    launch = result.json()["data"]
    assert launch["status"] == "manual" and not observed.exists()
    folder = files.launch_root() / launch["id"]
    command = shlex.split(launch["manual_command"])
    assert command == ["sh", str(folder / "terminal.command")]

    # Play the user's manual action only on the isolated, generated script.
    await asyncio.to_thread(subprocess.run, ["/bin/sh", command[1]], check=True, timeout=10,
                            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    cwd, args, marker = json.loads(observed.read_text())
    assert cwd == project.root_path and not folder.exists()
    first, text = args[-1].split("\n", 1)
    assert launch["id"][:8] in first and "Codex" in first and text == prompt
    if host == "codex":
        assert args[:-1] == ["--no-daemon"] and marker == launch["id"]
        session_id = str(uuid4())
        payload = {"harness": "codex", **_codex_metadata(marker, session_id)}
    else:
        session_id = launch["session_id"]
        assert args[:-1] == ["--session-id", session_id] and marker is None
        payload = {}
    hook = await client.post("/api/hooks/event", json={
        **payload, "hook_event_name": "SessionStart", "session_id": session_id, "cwd": cwd,
    })
    assert hook.status_code == 200, hook.text
    record = (await client.get(f"/api/session-launches/{launch['id']}")).json()["data"]
    assert (record["status"], record["session_id"], record["manual_command"]) == ("arrived", session_id, "")
    roster = await client.get("/api/channels/identities", params={"project_id": project.id, "include_history": True})
    assert roster.json()["data"]["items"][0]["launch"]["id"] == launch["id"]
    windows._run.assert_not_awaited()


async def test_codex_prompt_recovers_start_blocked_by_writer(arrivals, production_limits):
    _, repo, project = arrivals
    store = SessionLaunchStore(repo.db_url)
    launch = await store.create(SessionLaunch(host="codex", project_id=project.id, cwd=project.root_path,
                                              prompt="hello", status="opened"))
    await launch_arrivals.start(repo)
    session_id = str(uuid4())
    metadata = _codex_metadata(launch.id, session_id)
    payload = {"cwd": project.root_path, "session_id": session_id, **metadata}

    async def observe(event):
        return await launch_arrivals.observe(
            repo, {**payload, "hook_event_name": event}, harness=HarnessId.CODEX,
            observation=metadata["codex_observation"], at=utc_now(),
        )

    async with get_engine(repo.db_url).connect() as writer:
        await writer.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            assert await asyncio.wait_for(observe("SessionStart"), timeout=2) is None
            prompt = asyncio.create_task(observe("UserPromptSubmit"))
            done, _ = await asyncio.wait({prompt}, timeout=0.3)
            assert not done, "the background job gave up on a brief write lock"
        finally:
            await writer.rollback()
    result = await asyncio.wait_for(prompt, timeout=5)
    assert result is not None and result.session_id == session_id
    assert (await store.get(launch.id)).status == "arrived"
