"""Read positions saved under the earlier file identity are pruned at start.

Reads look a log file up by its current identity, so a position saved under the
earlier one is never read again. Such a position goes when its file has a current
one; a file read only under earlier identities keeps the one read furthest. Nothing
else is touched, and a second start prunes nothing more.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.connection import _sqlite_migrate, close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import CodexUsageSourceCursor

HOME, OTHER_HOME = "a" * 64, "b" * 64


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _cursor(name: str, file: str, *, current: bool, offset: int, storage: str = HOME,
            prefix_length: int = 4096) -> CodexUsageSourceCursor:
    return CodexUsageSourceCursor(
        source_namespace=storage, source_id=_digest(name), revision=1, offset=offset,
        chain_sha256=_digest("chain"), checkpoint_sha256=_digest("checkpoint"), prefix_sha256=_digest(file),
        prefix_length=prefix_length,
        # Every scan since the current identity saves the file's size and time.
        source_size=offset if current else None, source_mtime_ns=1 if current else None,
    )


CURSORS = {
    "live-now": _cursor("live-now", "live", current=True, offset=900),
    "live-before-1": _cursor("live-before-1", "live", current=False, offset=900),
    "live-before-2": _cursor("live-before-2", "live", current=False, offset=400),
    "gone-1": _cursor("gone-1", "gone", current=False, offset=10),
    "gone-2": _cursor("gone-2", "gone", current=False, offset=50),
    "gone-3": _cursor("gone-3", "gone", current=False, offset=30),
    "other-home": _cursor("other-home", "live", current=False, offset=5, storage=OTHER_HOME),
    "empty-1": _cursor("empty-1", "", current=False, offset=0, prefix_length=0),
    "empty-2": _cursor("empty-2", "", current=False, offset=0, prefix_length=0),
}
KEPT = {"live-now", "gone-2", "other-home", "empty-1", "empty-2"}


def _names(db_path: Path) -> set[str]:
    by_id = {cursor.source_id: name for name, cursor in CURSORS.items()}
    with sqlite3.connect(db_path) as con:
        return {by_id[row[0]] for row in con.execute("SELECT source_id FROM codex_usage_source_cursors")}


@pytest.mark.asyncio
async def test_an_upgrade_prunes_the_positions_no_read_takes(tmp_path: Path, caplog):
    db_path = tmp_path / "cursors.sqlite"
    url = f"sqlite+aiosqlite:///{db_path}"
    await StorageRepository(db_url=url).init_db()
    await close_db()
    with sqlite3.connect(db_path) as con:
        con.executemany(
            "INSERT INTO codex_usage_source_cursors (source_id, source_namespace, revision, payload) "
            "VALUES (?, ?, ?, ?)",
            [(cursor.source_id, cursor.source_namespace, cursor.revision, json.dumps(cursor.model_dump(mode="json")))
             for cursor in CURSORS.values()])

    with caplog.at_level(logging.INFO, logger="aiteam.storage.connection"):
        _sqlite_migrate(str(db_path))
        assert _names(db_path) == KEPT
        _sqlite_migrate(str(db_path))  # a second start prunes nothing more
        assert _names(db_path) == KEPT
    # The log says how many went, so an upgrade's pruning can be checked from it
    assert [r.getMessage() for r in caplog.records if "superseded" in r.getMessage()] == [
        f"Pruned {len(CURSORS) - len(KEPT)} superseded Codex read positions"]

    journal = CodexUsageJournalRepository(url)
    try:
        live = CURSORS["live-now"]
        assert await journal.get_cursor(live.source_id) == live
        assert set(await journal.read_states(HOME)) == {live.source_id}
    finally:
        await close_db()
