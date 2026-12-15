"""Historical evidence for the selected host directories, independent of current configuration."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import aiosqlite

from aiteam.types import HarnessId


async def _observed(connection: aiosqlite.Connection, query: str, values: tuple) -> bool | None:
    try:
        async with connection.execute(query, values) as cursor:
            return await cursor.fetchone() is not None
    except sqlite3.Error:
        # An old schema, or an inaccessible database, is not evidence of absence.
        return None


async def history(db: Path, *, cc: Path, codex: Path) -> dict[str, bool | None]:
    """Read at most one result per host. Never create a database, schema or WAL for diagnosis."""
    unknown = {"cc": None, "codex": None}
    if not db.is_file():
        return unknown
    has_wal = Path(str(db) + "-wal").is_file()
    if has_wal and not Path(str(db) + "-shm").is_file():
        return unknown
    options = "?mode=ro" if has_wal else "?mode=ro&immutable=1"
    try:
        async with aiosqlite.connect(db.resolve().as_uri() + options, uri=True, timeout=0.5) as con:
            return {
                "cc": await _observed(
                    con, "SELECT 1 FROM cc_session_config_dirs WHERE config_dir IN (?, ?) LIMIT 1",
                    (str(cc), str(cc.resolve())),
                ),
                "codex": await _observed(
                    con, "SELECT 1 FROM agents WHERE harness = ? AND codex_home_dir IN (?, ?) LIMIT 1",
                    (HarnessId.CODEX.value, str(codex), str(codex.resolve())),
                ),
            }
    except (OSError, sqlite3.Error):
        return unknown
