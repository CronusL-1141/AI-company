"""The single-name storage contract, verified across SQLite restarts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from aiteam.storage.connection import get_engine, get_session, init_db
from aiteam.storage.models import ChannelIdentityDeclarationModel
from aiteam.types import ChannelDeclarationDetails

LEGACY_FIXTURES = Path(__file__).parents[2] / "integration" / "single_name_upgrade"
PROJECT_ID = "00000000-0000-4000-8000-000000000001"
LEGACY_TASK = "1234abcd-0000-4000-8000-000000000001"
LEGACY_SESSION = "upgrade-cc-a"
REVOKED_AT = "2024-07-02 00:00:00.000000"


async def _start(database: Path) -> None:
    url = f"sqlite+aiosqlite:///{database}"
    try:
        await init_db(url)
    finally:
        await get_engine(url).dispose()


def _seed_legacy(database: Path) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        for fixture in ("legacy_schema.sql", "legacy_rows.sql"):
            connection.executescript((LEGACY_FIXTURES / fixture).read_text(encoding="utf-8"))


def _insert_name(connection: sqlite3.Connection, name: str, kind: str, session: str = "new-session") -> None:
    connection.execute(
        "INSERT INTO channel_session_names (project_id, name, session_id, kind, since) VALUES (?, ?, ?, ?, ?)",
        (PROJECT_ID, name, session, kind, "2024-07-02 00:00:00.000000"),
    )


@pytest.mark.parametrize("upgraded", [False, True], ids=["new", "upgraded"])
async def test_one_default_and_one_declared_name_allow_multiple_old_names(tmp_path, upgraded):
    """Given a new or legacy database, startup enforces live uniqueness and keeps history."""
    database = tmp_path / "names.db"
    if upgraded:
        _seed_legacy(database)
    await _start(database)

    with closing(sqlite3.connect(database)) as connection, connection:
        _insert_name(connection, "cc-new-session", "base")
        _insert_name(connection, "current-name", "declared")
        _insert_name(connection, "former-name-one", "old")
        _insert_name(connection, "former-name-two", "old")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_name(connection, "invalid-second-default", "base")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_name(connection, "invalid-second-declared", "declared")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_name(connection, "former-name-one", "declared", session="different-session")

    await _start(database)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT kind, name FROM channel_session_names WHERE session_id = 'new-session' ORDER BY kind, name"
        ).fetchall() == [
            ("base", "cc-new-session"),
            ("declared", "current-name"),
            ("old", "former-name-one"),
            ("old", "former-name-two"),
        ]


async def test_upgrade_preserves_revocation_and_keeps_legacy_task_for_rollback(tmp_path):
    """Given a legacy attachment, upgrade carries its timestamp forward and never revives a revocation."""
    database = tmp_path / "tasks.db"
    _seed_legacy(database)
    await _start(database)

    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute(
            "SELECT session_id, task_id, project_id, active, applied_at, source FROM channel_session_tasks"
        ).fetchall() == [
            (LEGACY_SESSION, LEGACY_TASK, PROJECT_ID, 1, "2024-07-01 00:03:00.000000", "upgrade"),
        ]
        connection.execute(
            "UPDATE channel_session_tasks SET active = 0, applied_at = ?, source = 'declared' "
            "WHERE session_id = ? AND task_id = ?", (REVOKED_AT, LEGACY_SESSION, LEGACY_TASK),
        )

    await _start(database)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT active, applied_at, source FROM channel_session_tasks WHERE session_id = ? AND task_id = ?",
            (LEGACY_SESSION, LEGACY_TASK),
        ).fetchall() == [(0, REVOKED_AT, "declared")]
        assert connection.execute(
            "SELECT task_id FROM channel_session_identities WHERE session_id = ?", (LEGACY_SESSION,),
        ).fetchone() == (LEGACY_TASK,)


async def test_upgrade_closes_only_legacy_channel_notices_and_handles_rollback_writes(tmp_path):
    """Legacy key rows are closed in place, including those revived during a rollback."""
    database = tmp_path / "notices.db"
    _seed_legacy(database)
    legacy_e10 = f"channel_mention:task-1234abcd:{PROJECT_ID}:{LEGACY_SESSION}:2024-07-01T01:04:00+00:00"
    kept_e10 = f"channel_mention_session:{PROJECT_ID}:{LEGACY_SESSION}:2024-07-01T01:04:00+00:00"
    rollback_e10 = f"channel_mention:session:{PROJECT_ID}:{LEGACY_SESSION}:2024-07-01T01:04:00+00:00"
    await _start(database)

    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute(
            "SELECT catalog_id, status, cleared_at IS NOT NULL FROM notices ORDER BY key",
        ).fetchall() == [
            ("channel_mention", "cleared", 1),
            ("channel_mention", "cleared", 1),
            ("channel_shared_mention", "cleared", 1),
        ]
        connection.executemany(
            """
            INSERT INTO notices (key, catalog_id, variant, params, project_id, session_id, host, source, status,
                                 first_seen_at, last_seen_at)
            SELECT ?, catalog_id, variant, params, project_id, session_id, host, source, ?, first_seen_at, last_seen_at
            FROM notices WHERE key = ?
            """, [(kept_e10, "active", legacy_e10), (rollback_e10, "snoozed", legacy_e10)],
        )
        connection.execute("UPDATE notices SET status = 'active', cleared_at = NULL WHERE key = ?", (legacy_e10,))

    await _start(database)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT key, status, cleared_at IS NOT NULL FROM notices WHERE key IN (?, ?, ?) ORDER BY key",
            (kept_e10, legacy_e10, rollback_e10),
        ).fetchall() == [(rollback_e10, "cleared", 1), (legacy_e10, "cleared", 1), (kept_e10, "active", 0)]
        cleared_at = connection.execute("SELECT cleared_at FROM notices ORDER BY key").fetchall()

    await _start(database)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT cleared_at FROM notices ORDER BY key").fetchall() == cleared_at


@pytest.mark.parametrize("upgraded", [False, True], ids=["new", "upgraded"])
async def test_task_changes_roundtrip_with_nullable_declaration_columns(tmp_path, upgraded):
    database = tmp_path / "declarations.db"
    if upgraded:
        _seed_legacy(database)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                """
                INSERT INTO channel_identity_declarations
                    (id, session_id, project_id, want_task, want_project, state, reason, problem, holder,
                     superseded, created_at)
                VALUES ('legacy', ?, ?, ?, '', 'pending', '', '', '', '', ?)
                """, (LEGACY_SESSION, PROJECT_ID, LEGACY_TASK, REVOKED_AT),
            )
    await _start(database)

    url = f"sqlite+aiosqlite:///{database}"
    details = ChannelDeclarationDetails(previous_name="old", new_name="new", added_task_ids=(LEGACY_TASK,))
    try:
        async with get_session(url) as session:
            session.add(ChannelIdentityDeclarationModel(
                id="new", session_id=LEGACY_SESSION, project_id=PROJECT_ID, state="pending",
                add_tasks=[LEGACY_TASK], drop_tasks=[], details=details.model_dump(mode="json"),
            ))
        await get_engine(url).dispose()

        async with get_session(url) as session:
            declaration = (await session.get(ChannelIdentityDeclarationModel, "new")).to_pydantic()
            assert declaration.add_tasks == [LEGACY_TASK]
            assert declaration.drop_tasks == []
            assert declaration.want_task is None
            assert declaration.details == details
            if upgraded:
                legacy = (await session.get(ChannelIdentityDeclarationModel, "legacy")).to_pydantic()
                assert legacy.add_tasks is None
                assert legacy.drop_tasks is None
                assert legacy.want_task == LEGACY_TASK
                assert legacy.details is None
    finally:
        await get_engine(url).dispose()
