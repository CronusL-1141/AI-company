"""Session lists carry the title the session's own host shows (aiteam.api.session_titles).

Driven through the HTTP routes that list sessions: the project summary, the execution
lanes and the project's history rows. Each test has its own Claude Code config folder
and Codex home under tmp_path; the reader's caches are keyed by path, so tests share
nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api import session_probe
from aiteam.api.deps import get_repository
from aiteam.api.routes import execution, projects
from aiteam.api.session_titles import TITLE_MAX_CHARS
from aiteam.clock import utc_now
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.types import AgentStatus, HarnessId, TeamStatus

CC_SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CODEX_SESSION = "11111111-2222-3333-4444-555555555555"


class World:
    def __init__(self, client: httpx.AsyncClient, repo: StorageRepository, root: Path, codex_home: Path) -> None:
        self.client, self.repo, self.root, self.codex_home = client, repo, root, codex_home
        self.project_id = ""

    async def summary(self) -> dict:
        response = await self.client.get(f"/api/projects/{self.project_id}/summary")
        assert response.status_code == 200, response.text
        return response.json()

    async def row(self, session_id: str) -> dict:
        rows = {row["session_id"]: row for row in (await self.summary())["sessions"]}
        return rows[session_id]

    async def leader(self, session_id: str, harness: HarnessId, *, transcript: Path | None = None,
                     team_id: str | None = None):
        if team_id is None:
            team_id = (await self.repo.create_team(name=f"fixture-{uuid4().hex}", project_id=self.project_id,
                                                   mode="coordinate")).id
        agent = await self.repo.create_agent(team_id=team_id, name="Leader", role="leader", source="hook",
                                             session_id=session_id)
        return await self.repo.update_agent(
            agent.id, project_id=self.project_id, status=AgentStatus.WAITING, harness=harness,
            last_active_at=utc_now(), transcript_path=str(transcript) if transcript else None)

    def state_db(self, threads: dict[str, tuple[str | None, str]], *, wal: bool = False) -> Path:
        """A Codex state database with the columns the reader uses; closed, so no sidecar is left."""
        self.codex_home.mkdir(exist_ok=True)
        path = self.codex_home / "state_5.sqlite"
        with closing(sqlite3.connect(path)) as db:
            if wal:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, name TEXT, title TEXT NOT NULL)")
            db.executemany("INSERT OR REPLACE INTO threads VALUES (?, ?, ?)",
                           [(thread_id, name, title) for thread_id, (name, title) in threads.items()])
            db.commit()
        return path


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migrated_db) -> AsyncIterator[World]:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    # Live probing is the summary's other source of sessions; these tests are about titles.
    monkeypatch.setattr(session_probe, "detect_live_sessions", lambda root_path: [])
    db_url = migrated_db(tmp_path / 'titles.db')
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    app = FastAPI()
    app.include_router(projects.router)
    app.include_router(execution.router)
    app.dependency_overrides[get_repository] = lambda: repo
    root = tmp_path / "project"
    root.mkdir()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False,
        ) as client:
            w = World(client, repo, root, codex_home)
            response = await client.post("/api/projects", json={"name": "titles", "root_path": str(root)})
            assert response.status_code == 201, response.text
            w.project_id = response.json()["data"]["id"]
            yield w
    finally:
        await get_engine(db_url).dispose()


def _title_line(kind: str, title: str, session_id: str = CC_SESSION) -> dict:
    field = "customTitle" if kind == "custom-title" else "aiTitle"
    return {"type": kind, field: title, "sessionId": session_id}


def _message(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _write(path: Path, records: list[dict], *, mode: str = "w") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as stream:
        # Compact, as Claude Code writes its transcript.
        stream.writelines(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in records)
    return path


def _keep_size_and_time(path: Path, change) -> None:
    """Change the file's bytes, leaving its size and modification time as they were."""
    before = path.stat()
    change()
    assert path.stat().st_size == before.st_size
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def _files(*folders: Path) -> set[str]:
    return {str(path) for folder in folders if folder.exists() for path in folder.rglob("*")}


# ── Claude Code ──────────────────────────────────────────────────────────────


async def test_claude_code_session_shows_its_latest_host_title(world: World, tmp_path: Path) -> None:
    transcript = _write(tmp_path / "elsewhere" / f"{CC_SESSION}.jsonl", [
        _message("first"), _title_line("ai-title", "Early title"), _message("more"),
        _title_line("ai-title", "Fix the import path"), _message("last"),
    ])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)

    row = await world.row(CC_SESSION)

    assert row["title"] == "Fix the import path"
    assert row["name"] == "Leader"


async def test_a_renamed_claude_code_session_shows_the_users_title(world: World, tmp_path: Path) -> None:
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [
        _message("first"), _title_line("custom-title", "release prep"), _title_line("ai-title", "Prepare release"),
        _message("more"), _title_line("ai-title", "Prepare the release notes"),
    ])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)

    assert (await world.row(CC_SESSION))["title"] == "release prep"


async def test_a_new_claude_code_title_is_seen_on_the_next_request(world: World, tmp_path: Path) -> None:
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [_message("first"), _title_line("ai-title", "Old title")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)
    assert (await world.row(CC_SESSION))["title"] == "Old title"

    _write(transcript, [_message("next"), _title_line("ai-title", "New title"), _message("after")], mode="a")

    assert (await world.row(CC_SESSION))["title"] == "New title"


async def test_claude_code_session_without_a_title_has_none(world: World, tmp_path: Path) -> None:
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [_message("no title yet")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)

    row = await world.row(CC_SESSION)

    assert row["title"] is None
    assert row["name"] == "Leader"


async def test_a_transcript_that_cannot_be_read_leaves_the_title_empty(world: World, tmp_path: Path) -> None:
    missing, folder = "a1" + CC_SESSION[2:], "a2" + CC_SESSION[2:]
    (tmp_path / f"{folder}.jsonl").mkdir()
    await world.leader(missing, HarnessId.CLAUDE_CODE, transcript=tmp_path / f"{missing}.jsonl")
    await world.leader(folder, HarnessId.CLAUDE_CODE, transcript=tmp_path / f"{folder}.jsonl")

    rows = {row["session_id"]: row for row in (await world.summary())["sessions"]}

    assert rows[missing]["title"] is None
    assert rows[folder]["title"] is None


async def test_a_session_without_a_recorded_transcript_is_found_in_the_project_folder(
    world: World, tmp_path: Path,
) -> None:
    folder = tmp_path / "claude" / "projects" / session_probe.project_slug(str(world.root))
    _write(folder / f"{CC_SESSION}.jsonl", [_message("hi"), _title_line("ai-title", "Found in the folder")])

    row = await world.row(CC_SESSION)

    assert row["title"] == "Found in the folder"
    assert row["name"] == f"Session-{CC_SESSION[:8]}"


async def test_an_unchanged_transcript_is_not_read_again(world: World, tmp_path: Path) -> None:
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [_message("first"), _title_line("ai-title", "Title AAAA")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)
    assert (await world.row(CC_SESSION))["title"] == "Title AAAA"

    _keep_size_and_time(transcript, lambda: transcript.write_text(
        transcript.read_text(encoding="utf-8").replace("Title AAAA", "Title BBBB"), encoding="utf-8"))

    assert (await world.row(CC_SESSION))["title"] == "Title AAAA"
    os.utime(transcript, ns=(time.time_ns(), time.time_ns()))
    assert (await world.row(CC_SESSION))["title"] == "Title BBBB"


# ── Codex ────────────────────────────────────────────────────────────────────


async def test_codex_session_shows_its_thread_name(world: World) -> None:
    world.state_db({CODEX_SESSION: ("Check the cloud test hang", "you look at the feedback file")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)

    row = await world.row(CODEX_SESSION)

    assert row["title"] == "Check the cloud test hang"
    assert row["name"] == "Leader"


async def test_an_unnamed_codex_thread_shows_the_first_line_of_its_title(world: World) -> None:
    world.state_db({CODEX_SESSION: (None, "\n  Review   brief (in English)\n\n1. Subject: the worktree\n")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    assert (await world.row(CODEX_SESSION))["title"] == "Review brief (in English)"

    world.state_db({CODEX_SESSION: (None, "x" * (TITLE_MAX_CHARS + 50))})
    os.utime(world.codex_home / "state_5.sqlite", ns=(time.time_ns(), time.time_ns()))
    assert (await world.row(CODEX_SESSION))["title"] == "x" * TITLE_MAX_CHARS


async def test_a_new_codex_name_is_seen_on_the_next_request(world: World) -> None:
    world.state_db({CODEX_SESSION: ("First name", "prompt")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    assert (await world.row(CODEX_SESSION))["title"] == "First name"

    world.state_db({CODEX_SESSION: ("Renamed by the host", "prompt")})

    assert (await world.row(CODEX_SESSION))["title"] == "Renamed by the host"


async def test_codex_thread_without_a_title_has_none(world: World) -> None:
    world.state_db({CODEX_SESSION: ("", "  ")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)

    assert (await world.row(CODEX_SESSION))["title"] is None


async def test_a_missing_or_locked_codex_state_database_answers_normally(world: World) -> None:
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    assert (await world.row(CODEX_SESSION))["title"] is None

    path = world.state_db({CODEX_SESSION: ("Named", "prompt")}, wal=True)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("PRAGMA locking_mode=EXCLUSIVE")
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE threads SET name = 'Being renamed'")
        started = time.monotonic()
        row = await world.row(CODEX_SESSION)
        assert time.monotonic() - started < 5
        assert row["title"] is None
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert (await world.row(CODEX_SESSION))["title"] == "Named"


async def test_a_codex_state_database_that_cannot_be_reached_drops_only_codex_titles(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = world.state_db({CODEX_SESSION: ("Named", "prompt")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [_title_line("ai-title", "Still read")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)
    real_stat = Path.stat

    def refusing(self: Path, *args, **kwargs):
        # The folder the database is in refuses, as an unreadable config folder or a failing disk does.
        if self.parent == path.parent:
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", refusing)

    rows = {row["session_id"]: row for row in (await world.summary())["sessions"]}
    assert (rows[CODEX_SESSION]["title"], rows[CC_SESSION]["title"]) == (None, "Still read")
    response = await world.client.get("/api/execution/lanes", params={"session_id": CODEX_SESSION})
    assert response.status_code == 200, response.text
    assert response.json()["sessions"][0]["title"] is None

    monkeypatch.setattr(Path, "stat", real_stat)
    assert (await world.row(CODEX_SESSION))["title"] == "Named"


async def test_an_unchanged_codex_state_database_is_not_read_again(world: World) -> None:
    path = world.state_db({CODEX_SESSION: ("Name AAAA", "prompt")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    assert (await world.row(CODEX_SESSION))["title"] == "Name AAAA"

    _keep_size_and_time(path, lambda: world.state_db({CODEX_SESSION: ("Name BBBB", "prompt")}))

    assert (await world.row(CODEX_SESSION))["title"] == "Name AAAA"
    os.utime(path, ns=(time.time_ns(), time.time_ns()))
    assert (await world.row(CODEX_SESSION))["title"] == "Name BBBB"


async def test_reading_titles_creates_no_file(world: World, tmp_path: Path) -> None:
    world.state_db({CODEX_SESSION: ("Quiet", "prompt")}, wal=True)
    await world.leader(CODEX_SESSION, HarnessId.CODEX)
    transcript = _write(tmp_path / "claude" / "projects" / "x" / f"{CC_SESSION}.jsonl",
                        [_title_line("ai-title", "Read only")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript)
    before = _files(world.codex_home, tmp_path / "claude")

    rows = {row["session_id"]: row for row in (await world.summary())["sessions"]}

    assert (rows[CODEX_SESSION]["title"], rows[CC_SESSION]["title"]) == ("Quiet", "Read only")
    assert _files(world.codex_home, tmp_path / "claude") == before


# ── The other session lists ──────────────────────────────────────────────────


async def test_execution_lanes_name_the_session_by_its_title(world: World, tmp_path: Path) -> None:
    folder = tmp_path / "claude" / "projects" / session_probe.project_slug(str(world.root))
    _write(folder / f"{CC_SESSION}.jsonl", [_title_line("ai-title", "Lane title")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE)
    world.state_db({CODEX_SESSION: ("Codex lane title", "prompt")})
    await world.leader(CODEX_SESSION, HarnessId.CODEX)

    for session_id, title in ((CC_SESSION, "Lane title"), (CODEX_SESSION, "Codex lane title")):
        response = await world.client.get("/api/execution/lanes", params={"session_id": session_id})
        assert response.status_code == 200, response.text
        assert response.json()["sessions"][0]["title"] == title


async def test_project_history_rows_name_their_session_by_its_title(world: World, tmp_path: Path) -> None:
    team = await world.repo.create_team(
        name=f"session-{CC_SESSION[:8]}", mode="coordinate", project_id=world.project_id,
        config={"kind": "session", "owner_session_id": CC_SESSION})
    transcript = _write(tmp_path / f"{CC_SESSION}.jsonl", [_title_line("ai-title", "History title")])
    await world.leader(CC_SESSION, HarnessId.CLAUDE_CODE, transcript=transcript, team_id=team.id)
    await world.repo.update_team(team.id, status=TeamStatus.COMPLETED)

    response = await world.client.get(f"/api/projects/{world.project_id}/session-runs")

    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert item["kind"] == "session"
    assert item["session"]["title"] == "History title"
