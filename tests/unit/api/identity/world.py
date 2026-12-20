"""A world for the channel identity tests: the real app on a file database, hosts shaped as they post.

Every case runs the real app (hook route, translator, channel and identity routes,
notice ledger) on a file database copied from a migrated template. Hook events are
shaped the way each host's entry sends them: Claude Code without ``harness``, Codex
with ``harness=codex``, the underscore tool prefix and its observation block. Reads
cross the persistence boundary through ``Api.restart``: engines closed, a new
repository and translator, and what the API keeps in memory forgotten, the map of
sessions to config folders included (its table stays, as across a real restart).

A Claude Code session is present when its config folder's session registry has a
live record for it; the registry here is a temporary folder the hook events point
at (``transcript_path``), outside the API's own folder, and the pid is this test
process. A Codex thread is present while its Leader row saw activity in the last
12 hours.

The notice detectors run without the production deadlines (testlib.unhurried_detectors):
on a busy machine the inbox count outlasts its 0.3s, the prompt carries no mention
and the ack clears nothing, where an idle machine's would. ``slow_inbox_count`` makes
the count that slow, with no real wait.

The fixtures (``api`` and what it is built from) are in this package's conftest.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

import httpx

from aiteam.api import cc_config_scope, codex_windows, deps
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.clock import utc_now
from aiteam.services.notices import ledger
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository

PROJECT_FOLDER = "AI team OS"
SLUG = "ai-team-os"
CC_TOOL = "mcp__ai-team-os__channel_identity"
CODEX_TOOL = "mcp__ai_team_os__channel_identity"


def cc_session(prefix: str = "") -> str:
    """A Claude Code session id (version 4); ``prefix`` fixes its first hex digits."""
    raw = uuid.uuid4().hex
    raw = (prefix + raw[len(prefix):])[:32]
    return str(uuid.UUID(raw[:12] + "4" + raw[13:16] + "8" + raw[17:]))


def codex_thread(tail: str) -> str:
    """A Codex thread id (version 7: a millisecond clock first, ``tail`` in its random last group)."""
    return f"01a24fba-1475-7cb0-b0dd-{tail:0>12}"


def slow_inbox_count(monkeypatch, seconds: float) -> None:
    """Every session inbox count takes ``seconds`` of the event loop's time, with no real wait.

    The loop's clock is ``seconds`` ahead while the count yields once, so every timer
    due by then (a detector's deadline among them) fires as it would on a machine that slow.
    """
    count = StorageRepository.count_inbox_unread

    async def slow(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        clock = loop.time
        loop.time = lambda: clock() + seconds
        try:
            await asyncio.sleep(0)
        finally:
            del loop.time
        return await count(self, *args, **kwargs)

    monkeypatch.setattr(StorageRepository, "count_inbox_unread", slow)


class Api:
    """One API process lifetime at a time over the same database file."""

    def __init__(self, tmp_path: Path, app) -> None:
        self.app = app
        self.tmp_path = tmp_path
        self.db_path = tmp_path / "identity.db"
        self.db_url = f"sqlite+aiosqlite:///{self.db_path}"
        self.root = tmp_path / PROJECT_FOLDER
        self.root.mkdir()
        self.config = self.config_folder("cc-config")
        self.project_id = ""
        self.client: httpx.AsyncClient | None = None
        self.repo: StorageRepository | None = None
        self.translator: HookTranslator | None = None
        self.store = ChannelIdentityStore(self.db_url)
        self._calls = 0
        self.windows: dict[str, tuple[codex_windows.WindowTarget, ...]] = {}

    def window_snapshot(self, *, refresh: bool = False) -> codex_windows.WindowSnapshot:
        views = tuple(
            codex_windows.CodexWindow(f"fixture-{sid}", owner.pid, owner.process_start_token, sid, owner.cwd,
                                      owner.codex_home, "terminal", "standalone", "thread")
            for sid, owners in self.windows.items() for owner in owners if owner.kind == "standalone"
        )
        return codex_windows.WindowSnapshot(dict(self.windows), True, windows=views)

    def open_codex_window(self, thread: str, *, home: Path | None = None, sqlite_home: Path | None = None,
                          cwd: Path | None = None) -> None:
        self.windows[thread] = (codex_windows.WindowTarget(
            thread, os.getpid(), 1.0, "standalone", cwd or self.root, home, sqlite_home,
        ),)

    def config_folder(self, name: str) -> Path:
        folder = self.tmp_path / name
        (folder / "sessions").mkdir(parents=True)
        return folder

    async def start(self) -> None:
        """A new process's state: repository, event bus, translator (the schema is already migrated)."""
        self.repo = StorageRepository(db_url=self.db_url)
        bus = EventBus(repo=self.repo)
        self.translator = HookTranslator(repo=self.repo, event_bus=bus)
        deps._repository, deps._event_bus, deps._hook_translator = self.repo, bus, self.translator
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1")

    async def stop(self) -> None:
        if self.client is not None:
            await self.translator.drain(5)
            await self.client.aclose()
        deps._repository = deps._event_bus = deps._hook_translator = None
        await close_db()

    async def restart(self) -> None:
        await self.stop()
        cc_config_scope.forget_all()
        ledger.reset_memory()
        await self.start()

    # -- hosts -------------------------------------------------------------

    def register_cc(self, session_id: str, *, alive: bool = True, name: str = "", kind: str = "interactive",
                    config: Path | None = None) -> Path:
        """The session's record in its config folder's registry, as Claude Code writes it."""
        started_ms = int(time.time() * 1000) if alive else int((time.time() - 7 * 86400) * 1000)
        record = {"pid": os.getpid(), "sessionId": session_id, "cwd": str(self.root),
                  "startedAt": started_ms, "kind": kind, "entrypoint": "cli",
                  "name": name or f"{SLUG}-{session_id[:2]}", "status": "idle"}
        path = (config or self.config) / "sessions" / f"{session_id}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def cc_payload(self, event: str, session_id: str, *, cwd: Path | None = None, config: Path | None = None,
                   **extra) -> dict:
        return {"hook_event_name": event, "session_id": session_id, "cwd": str(cwd or self.root),
                "transcript_path": str((config or self.config) / "projects" / f"-{SLUG}" / f"{session_id}.jsonl"),
                **extra}

    async def cc(self, event: str, session_id: str, *, cwd: Path | None = None, config: Path | None = None,
                 **extra) -> dict:
        return await self.post(self.cc_payload(event, session_id, cwd=cwd, config=config, **extra))

    def codex_payload(self, event: str, thread: str, *, child: str | None = None, source_kind: str = "cli",
                      **extra) -> dict:
        observation = {"version": 1, "actor_id": child or thread, "root_session_id": thread,
                       "parent_thread_id": thread if child else None,
                       "source_kind": "subagent" if child else source_kind,
                       "agent_name": "Plato" if child else "", "agent_role": "member" if child else "leader",
                       "model": "", "transcript_path": "", "cli_version": ""}
        return {"hook_event_name": event, "harness": "codex", "session_id": thread, "cwd": str(self.root),
                "agent_id": child or "", "source_observed_at": utc_now().isoformat(),
                "codex_observation": observation, **extra}

    async def codex(self, event: str, thread: str, *, child: str | None = None, source_kind: str = "cli",
                    **extra) -> dict:
        return await self.post(self.codex_payload(event, thread, child=child, source_kind=source_kind, **extra))

    async def post(self, payload: dict) -> dict:
        obs = payload.get("codex_observation") or {}
        thread = obs.get("root_session_id")
        if (thread and not obs.get("parent_thread_id") and obs.get("source_kind") == "cli"
                and not payload.get("_hook_replay") and not payload.get("_codex_completion_replay")
                and thread not in self.windows):
            self.open_codex_window(thread)
        response = await self.client.post("/api/hooks/event", json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def next_call(self) -> str:
        self._calls += 1
        return f"call_{self._calls}"

    async def declare(self, session_id: str, *, codex: bool = False, config: Path | None = None,
                      **arguments) -> str:
        """One channel_identity call as the host reports it: PreToolUse, then PostToolUse with its arguments."""
        call = self.next_call()
        if codex:
            await self.codex("PreToolUse", session_id, tool_name=CODEX_TOOL, tool_input=arguments, tool_use_id=call)
            await self.codex("PostToolUse", session_id, tool_name=CODEX_TOOL, tool_input=arguments,
                             tool_use_id=call, tool_response="{}")
        else:
            await self.cc("PreToolUse", session_id, config=config, tool_name=CC_TOOL, tool_input=arguments,
                          tool_use_id=call)
            await self.cc("PostToolUse", session_id, config=config, tool_name=CC_TOOL, tool_input=arguments,
                          tool_use_id=call, tool_response=[{"type": "text", "text": "{}"}])
        return call

    async def touch(self, session_id: str, *, config: Path | None = None) -> None:
        """Any later tool call of a Claude Code main session."""
        await self.cc("PreToolUse", session_id, config=config, tool_name="Read", tool_input={"file_path": "x"},
                      tool_use_id=self.next_call())

    # -- reads ---------------------------------------------------------------

    async def identity(self, session_id: str):
        return await self.store.get(session_id)

    async def declarations(self, session_id: str):
        return await self.store.declarations(session_id)

    def name_rows(self) -> list[tuple[str, str, str]]:
        """(name, session id, kind) of every name in use, read from the file."""
        with sqlite3.connect(self.db_path) as connection:
            return sorted(connection.execute("SELECT name, session_id, kind FROM channel_session_names"))

    def stored_folders(self) -> dict[str, str]:
        """Session id -> config folder, as the API stored them, read from the file."""
        with sqlite3.connect(self.db_path) as connection:
            return dict(connection.execute("SELECT session_id, config_dir FROM cc_session_config_dirs"))

    def cursor_readers(self) -> set[str]:
        with sqlite3.connect(self.db_path) as connection:
            return {row[0] for row in connection.execute("SELECT reader FROM channel_read_cursors")}

    async def get(self, path: str, **params) -> dict:
        headers = params.pop("headers", None)
        response = await self.client.get(path, params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    async def roster(self, **params) -> list[dict]:
        return (await self.get("/api/channels/identities", project_id=self.project_id, **params))["items"]

    async def prompt(self, session_id: str, host: str = "cc", *, context_gen: str = "",
                     entrypoint: str = "cli", reader: str = "", emitted: list[str] | None = None) -> dict:
        body = {"host": host, "event": "UserPromptSubmit", "session_id": session_id, "cwd": str(self.root),
                "context_gen": context_gen, "reader": reader,
                "facts": {"emitted": emitted or [], "entrypoint": entrypoint}}
        response = await self.client.post("/api/notices/pending", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    async def send(self, mentions: list[str], *, channel: str = "team:identity",
                   project: str | None = None) -> httpx.Response:
        return await self.client.post(f"/api/channels/{channel}/messages", json={
            "sender": "peer", "content": "hello", "mentions": mentions,
            "project_id": self.project_id if project is None else project,
        })

    async def task(self, title: str = "S1a", task_id: str | None = None) -> str:
        """A task of the project's wall; ``task_id`` fixes its id (create_task always draws one)."""
        created = (await self.repo.create_task(None, title, project_id=self.project_id)).id
        if task_id is None:
            return created
        with sqlite3.connect(self.db_path) as connection:
            connection.execute("UPDATE tasks SET id = ? WHERE id = ?", (task_id, created))
        return task_id
