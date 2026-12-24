"""A service over one database file and the hosts' transcripts of a registered project, for
tests of what is made up for from transcripts. What is asserted is read back from the file."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path

from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.ids import cc_tool_activity_id
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from tests.cc_transcripts import Call, Transcript
from tests.codex_rollouts import Rollout

SESSION = "11111111-2222-4333-8444-555555555555"
ANOTHER = "99999999-2222-4333-8444-555555555555"
FROM_TRANSCRIPT = {"recorded_from": "transcript"}


class World:
    """A registered project, the hosts' transcripts of it, and the service over one database file."""

    def __init__(self, folder: Path, database: Path, url: str) -> None:
        self.root = folder / "project"
        self.root.mkdir()
        self.projects = folder / "config" / "projects"
        self.codex_home = folder / "codex"
        self.database = database
        self.repo = StorageRepository(db_url=url)
        self.restart()

    def restart(self) -> None:
        """A service process with nothing in memory."""
        self.translator = HookTranslator(repo=self.repo, event_bus=EventBus(repo=self.repo))

    async def start(self) -> None:
        """What a service start does about transcripts (deps.init_dependencies)."""
        self.restart()
        await self.translator.start_tool_call_reconcile()
        await self.translator.drain()

    async def post(self, payload: dict) -> dict:
        result = await self.translator.handle_event(payload)
        await self.translator.drain()
        return result

    def session(self, session_id: str = SESSION, **more) -> Transcript:
        return Transcript.main(self.projects, session_id, **{"cwd": str(self.root), **more})

    def codex(self, **more) -> Rollout:
        """The session file of a Codex session the user started in the project."""
        return Rollout(self.codex_home, **{"cwd": str(self.root), **more})

    def rows(self) -> dict[str, dict]:
        """Every activity row, by id."""
        return {row["id"]: row for row in self.query("SELECT * FROM agent_activities")}

    def row(self, call: Call, session_id: str = SESSION) -> dict:
        return self.rows()[cc_tool_activity_id(session_id, call.id)]

    def query(self, sql: str) -> list[dict]:
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql)]

    def agents(self) -> dict[str, dict]:
        return {row["name"]: row for row in self.query("SELECT * FROM agents")}


@asynccontextmanager
async def open_world(folder: Path, migrated_db: Callable[[Path], str], monkeypatch) -> AsyncIterator[World]:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder / "config"))
    monkeypatch.setenv("CODEX_HOME", str(folder / "codex"))
    database = folder / "aiteam.db"
    world = World(folder, database, migrated_db(database))
    await world.repo.create_project("project", root_path=str(world.root))
    await world.start()  # from here on, tool calls are taken from transcripts
    yield world
    await world.translator.drain()
    await close_db()
