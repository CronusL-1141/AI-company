"""The schema generation: which databases this code can handle
(docs/shared-local-service-design.md 4.7).

``SCHEMA_GENERATION`` goes up by one when the migrations, the set of tables whose
changes are captured, or the startup rewrite rules change in a way older code cannot
handle (it would rebuild what was dropped, drop triggers it does not know, rewrite
rows by old rules). The database keeps the highest generation that has opened it, in
a one-row table of its own: bookkeeping like Alembic's, outside the ORM, so it is
read before any model or migration runs. ``PRAGMA user_version`` is not used: it is
the clock convention marker (storage.connection.UTC_CLOCK_MARKER).

``READABLE_GENERATION`` is the highest generation this code opens. It is this code's own,
or the next one when a release learns to read something before a later release writes it:
the later one can then be taken back to this one, and to nothing before it. A database
of that next generation keeps its record when this code opens it.

The generations, each one more thing than the one before it:

1. The first one recorded.
2. The columns codex_usage_observations.payload, agent_activities.input_summary and
   agent_activities.output_summary may hold compressed text (aiteam.compressed_text,
   format 1, without a dictionary or with dictionary 1). That is all of it, for good:
   another column, format or dictionary, or any other change older code cannot handle,
   is generation 3.

Every initialization of a database goes through ``init_db``. It looks first, read-only,
before its engine connects (the connect hook switches the journal mode, a write), and
creates no file beside the database: a refused start leaves it as it was. It then records
the generation in the transaction that creates the tables, before the migrations run, so
that a start failing halfway through them still keeps older code away. A database without
the table counts as generation 0. ``scripts/check_schema_generation.py`` (I42) keeps the
migration code and these numbers together.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from aiteam import __version__

SCHEMA_GENERATION = 1
READABLE_GENERATION = 2

_TABLE = "aiteam_schema"
# SQLite's VFS that takes no file locks. A WAL index in the connection's own memory needs
# exclusive locking mode, whose write lock a read-only open cannot take.
_NO_LOCK_VFS = "win32-none" if os.name == "nt" else "unix-none"

# Runs one SQL statement with positional parameters and returns a cursor (fetchone).
_Execute = Callable[..., Any]


class SchemaTooNew(RuntimeError):  # noqa: N818 - the condition, as the design names it
    """The database is of a later generation than this code reads."""

    def __init__(self, database: str, generation: int, written_by: str) -> None:
        super().__init__(
            f"数据库 {database} 已由 {written_by} 升级到结构第 {generation} 代，本安装 {__version__} "
            f"只认到第 {READABLE_GENERATION} 代，没有改动它。请用 {written_by} 或更新的安装，或恢复升级前的备份。"
        )
        self.generation = generation


def _stored(execute: _Execute) -> tuple[int, str]:
    """(generation, version that wrote it); (0, "") for a database without the table."""
    if not execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_TABLE,)).fetchone():
        return 0, ""
    row = execute(f'SELECT generation, written_by FROM "{_TABLE}" WHERE id = 1').fetchone()
    return (row[0], row[1]) if row else (0, "")


def _refuse_above(database: str, stored: tuple[int, str]) -> int:
    generation, written_by = stored
    if generation > READABLE_GENERATION:
        raise SchemaTooNew(database, generation, written_by)
    return generation


@contextmanager
def _reading(database: Path, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    """A connection that reads *database* with what is committed in its WAL, and creates
    no file beside it. A plain ``mode=ro`` connection creates the -wal and -shm it does
    not find and leaves them behind.

    No WAL: every commit is in the database file, read as immutable. A WAL and its
    shared-memory index: read through the index, as any reader (a writer may be live).
    A WAL without its index (left by a crash, or copied without it): nobody has the
    database open; the index is built in this connection's memory, which takes
    exclusive locking mode before the first read and a VFS that does not lock.
    """
    wal, index = (database.with_name(database.name + suffix).exists() for suffix in ("-wal", "-shm"))
    private_index = wal and not index
    if not wal:
        query = "mode=ro&immutable=1"
    elif private_index:
        query = f"mode=ro&vfs={_NO_LOCK_VFS}"
    else:
        query = "mode=ro"
    with closing(sqlite3.connect(f"{database.absolute().as_uri()}?{query}", uri=True, timeout=timeout)) as connection:
        if private_index:
            connection.execute("PRAGMA locking_mode = EXCLUSIVE")
        yield connection


@contextmanager
def checked_reader(database: Path, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    """Read the generation and the requested state from the same read-only snapshot."""
    with _reading(database, timeout=timeout) as connection:
        connection.execute("BEGIN")
        _refuse_above(str(database), _stored(connection.execute))
        yield connection


def refuse_newer(database: Path) -> None:
    """Raise SchemaTooNew when *database* is of a later generation than this code reads.

    Only when the file exists, and read-only: nothing is created or written. The check in
    ``record`` repeats it under the write transaction.
    """
    if not database.is_file():
        return
    with checked_reader(database):
        pass


def recorded(sync_conn: Any) -> int:
    """The generation the database is at (``run_sync``)."""
    return _stored(sync_conn.exec_driver_sql)[0]


def record(sync_conn: Any) -> None:
    """Check the database again and raise its generation to this code's (``run_sync``).

    Run in init_db's table-creating transaction, before ``create_all``: a generation this
    code does not read, recorded since the read-only look, raises SchemaTooNew and the
    transaction writes nothing. A database already at this generation, or at the later one
    this code reads, gets no write: starting twice changes nothing, and lowering the record
    would let code open the database that cannot read all of it.
    """
    database = sync_conn.engine.url.database or ":memory:"
    if _refuse_above(database, _stored(sync_conn.exec_driver_sql)) >= SCHEMA_GENERATION:
        return
    sync_conn.exec_driver_sql(
        f'CREATE TABLE IF NOT EXISTS "{_TABLE}" (id INTEGER PRIMARY KEY CHECK (id = 1), '
        "generation INTEGER NOT NULL, written_by TEXT NOT NULL)")
    sync_conn.exec_driver_sql(
        f'INSERT INTO "{_TABLE}" (id, generation, written_by) VALUES (1, ?, ?) '
        "ON CONFLICT (id) DO UPDATE SET generation = excluded.generation, written_by = excluded.written_by",
        (SCHEMA_GENERATION, __version__),
    )
