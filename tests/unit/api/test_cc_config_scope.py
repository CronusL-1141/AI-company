"""aiteam.api.cc_config_scope: which config folder a request is about (design §4.2, batch 3)."""

from __future__ import annotations

import sqlite3
import urllib.parse
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam.api import cc_config_scope, deps
from aiteam.api.cc_config_scope import CcConfigScopeMiddleware, folder_of_transcript
from aiteam.clock import utc_now
from aiteam.paths import cc_config_dir, own_cc_config_dir
from aiteam.storage.cc_session_config_dirs import CcSessionConfigDirStore
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "own"))
    monkeypatch.setattr(deps, "_repository", None)  # no database unless a case opens one
    cc_config_scope.forget_all()
    yield
    cc_config_scope.forget_all()


@pytest.fixture()
async def database(tmp_path, monkeypatch, migrated_db):
    """The API's database, as the middleware finds it once the API has started."""
    path = tmp_path / "scope.db"
    repo = StorageRepository(db_url=migrated_db(path))
    await repo.init_db()
    monkeypatch.setattr(deps, "_repository", repo)
    yield path
    await close_db()


def _rows(path: Path) -> dict[str, tuple[str, str]]:
    """Session id -> (folder, last seen) as stored, read from the file."""
    with sqlite3.connect(path) as connection:
        return {sid: (folder, seen) for sid, folder, seen in connection.execute(
            "SELECT session_id, config_dir, last_seen_at FROM cc_session_config_dirs")}


def _named(session_id: bytes, folder: Path) -> list[tuple[bytes, bytes]]:
    return [(b"x-cc-session-id", session_id), (b"x-cc-config-dir", urllib.parse.quote(str(folder)).encode())]


@pytest.mark.parametrize(("transcript", "folder"), [
    ("/p/cfg/projects/-Users-me-repo/s1.jsonl", "/p/cfg"),
    ("/p/cfg/projects/-Users-me-repo/s1/subagents/workflows/wf_1/agent-x.jsonl", "/p/cfg"),
    ("/home/me/projects/cfg/projects/-home-me-projects-app/s1.jsonl", "/home/me/projects/cfg"),
    ("relative/projects/-x/s1.jsonl", None),
    ("/tmp/no-layout/s1.jsonl", None),
    ("", None),
    (None, None),
], ids=["main", "sub-agent", "projects-in-the-folder-path", "relative", "no-projects", "empty", "none"])
def test_folder_of_transcript(transcript, folder):
    assert folder_of_transcript(transcript) == (Path(folder) if folder else None)


async def _seen(scope_headers: list[tuple[bytes, bytes]]) -> Path:
    seen: list[Path] = []

    async def app(scope, receive, send):
        seen.append(cc_config_dir())

    await CcConfigScopeMiddleware(app)({"type": "http", "headers": scope_headers}, None, None)
    return seen[0]


async def test_the_header_binds_for_the_request_and_the_session_is_remembered(tmp_path):
    folder = tmp_path / "配置 目录"  # non-ASCII and a space travel percent-encoded

    assert await _seen(_named(b"s1", folder)) == folder
    assert cc_config_dir() == own_cc_config_dir() == tmp_path / "own"  # nothing leaks out of the request
    assert await _seen([(b"x-cc-session-id", b"s1")]) == folder  # a later call of the same session
    assert await _seen([(b"x-cc-session-id", b"s2")]) == tmp_path / "own"  # an unknown session
    assert await _seen([(b"x-cc-config-dir", b"relative/cfg")]) == tmp_path / "own"  # not accepted


async def test_a_sessions_folder_is_found_in_the_database_after_a_restart(tmp_path, database):
    """A later call that names only its session still binds the folder, with nothing left in memory."""
    folder = tmp_path / "配置 目录"
    assert await _seen(_named(b"s1", folder)) == folder
    cc_config_scope.forget_all()  # an API restart

    assert await _seen([(b"x-cc-session-id", b"s1")]) == folder
    assert await _seen([(b"x-cc-session-id", b"s2")]) == tmp_path / "own"
    assert {sid: folder for sid, (folder, _) in _rows(database).items()} == {"s1": str(folder)}


async def test_a_folder_is_stored_again_only_when_it_moved_and_storing_drops_month_old_rows(tmp_path, database):
    store = CcSessionConfigDirStore(f"sqlite+aiosqlite:///{database}")
    first, moved = tmp_path / "a", tmp_path / "b"
    await _seen(_named(b"s1", first))
    now, ages_ago = utc_now(), utc_now() - timedelta(days=3650)
    for session_id, folder, days in (("gone", "/old/cfg", 31), ("quiet", "/quiet/cfg", 29)):
        await store.save(session_id, folder, seen_at=now - timedelta(days=days), forget_before=ages_ago)
    before = _rows(database)

    await _seen(_named(b"s1", first))  # the same folder again: nothing is written
    assert _rows(database) == before
    await _seen(_named(b"s1", moved))
    after = _rows(database)

    assert sorted(after) == ["quiet", "s1"] and after["s1"][0] == str(moved) and after["s1"][1] > before["s1"][1]
    cc_config_scope.forget_all()
    assert await _seen([(b"x-cc-session-id", b"s1")]) == moved


@pytest.mark.parametrize("raw", ["/p/cfg/../victim", "/p/cfg/..", "/../x"], ids=["inner", "trailing", "leading"])
def test_a_reported_folder_with_a_parent_segment_is_refused(raw):
    assert cc_config_scope.accept(raw) is None


def _scoped_app():
    """The agents-config and models routes behind the scope middleware, as create_app stacks them."""
    from fastapi import FastAPI

    from aiteam.api.routes import agents_config, models

    app = FastAPI()
    app.include_router(agents_config.router)
    app.include_router(models.router)
    app.add_middleware(CcConfigScopeMiddleware)
    return app


async def test_a_forged_folder_header_never_gets_a_file_written(tmp_path):
    """Reads follow the request's folder; writes only ever go to the API's own folder."""
    import httpx

    victim = tmp_path / "victim"
    victim.mkdir()  # an existing folder: settings.json could be written there without a mkdir
    forged = {"X-CC-Config-Dir": urllib.parse.quote(str(victim))}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_scoped_app()), base_url="http://t") as client:
        template = await client.put("/api/agents-config/evil.md", headers=forged,
                                    json={"name": "evil", "prompt": "x"})
        model = await client.put("/api/models/default", headers=forged, json={"model": "some-model"})

    assert template.status_code == 200 and model.status_code == 200
    assert sorted(path.relative_to(tmp_path).as_posix() for path in victim.rglob("*")) == []
    own = tmp_path / "own"
    assert (own / "agents" / "evil.md").is_file()
    assert '"model": "some-model"' in (own / "settings.json").read_text(encoding="utf-8")
