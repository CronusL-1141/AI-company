"""The schema generation gate in init_db (aiteam.storage.schema_generation).

Every check reads the database file back through a connection of its own.
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest
from testlib import script_module

from aiteam import __version__
from aiteam.compressed_text import CODEX_USAGE_OBSERVATION, DICTIONARIES
from aiteam.runtime import upgrade
from aiteam.storage import schema_generation
from aiteam.storage.compressed_columns import CompressedJSON, CompressedText
from aiteam.storage.connection import close_db, init_db
from aiteam.storage.models import Base
from aiteam.storage.schema_generation import READABLE_GENERATION, SCHEMA_GENERATION, SchemaTooNew

ROOT = Path(__file__).resolve().parents[3]
file_state = script_module("sqlite_file_state").file_state


def _url(database: Path) -> str:
    return f"sqlite+aiosqlite:///{database}"


async def _init(database: Path) -> None:
    try:
        await init_db(_url(database))
    finally:
        await close_db()


def _read(database: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(sql).fetchall()


def _tables(database: Path) -> set[str]:
    return {name for (name,) in _read(database, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _content(database: Path) -> dict[str, tuple[int, str]]:
    """Rows and a hash of their content, table by table."""
    found = {}
    for table in sorted(_tables(database)):
        rows = _read(database, f'SELECT * FROM "{table}" ORDER BY rowid')
        found[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
    return found


def _set_generation(database: Path, generation: int, written_by: str = "9.9.9") -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS aiteam_schema (id INTEGER PRIMARY KEY CHECK (id = 1), "
                           "generation INTEGER NOT NULL, written_by TEXT NOT NULL)")
        connection.execute("INSERT OR REPLACE INTO aiteam_schema VALUES (1, ?, ?)", (generation, written_by))


async def test_a_new_database_is_at_this_codes_generation(tmp_path):
    database = tmp_path / "aiteam.db"
    await _init(database)
    assert _read(database, "SELECT generation, written_by FROM aiteam_schema") == [(SCHEMA_GENERATION, __version__)]


async def test_an_existing_database_gets_the_generation_and_keeps_its_rows(tmp_path):
    """A database from before the gate: its rows stay as they are, the table is added,
    and a second start writes nothing at all."""
    database = tmp_path / "aiteam.db"
    await _init(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE aiteam_schema")
        connection.execute("INSERT INTO projects (id, name, root_path, description, config, created_at, updated_at) "
                           "VALUES ('p1', 'kept', '/x', '', '{}', '2026-12-01 00:00:00', '2026-12-01 00:00:00')")
    before = _content(database)
    await _init(database)
    after = _content(database)
    assert after.pop("aiteam_schema")[0] == 1
    assert after == before
    once = _content(database)
    await _init(database)
    assert _content(database) == once


async def test_a_database_of_a_later_generation_is_refused_untouched(tmp_path):
    """Closed cleanly, the database has no -wal or -shm; refusing it creates neither."""
    database = tmp_path / "aiteam.db"
    await _init(database)
    _set_generation(database, READABLE_GENERATION + 1, written_by="1.99.0")
    before = file_state(database)
    with pytest.raises(SchemaTooNew) as refused:
        await _init(database)
    assert file_state(database) == before
    message = str(refused.value)
    assert "1.99.0" in message and f"第 {READABLE_GENERATION + 1} 代" in message
    assert f"只认到第 {READABLE_GENERATION} 代" in message


# A writer that commits and dies before any checkpoint: the commit is in the WAL only.
_CRASHING_WRITER = (
    "import os, sqlite3, sys\n"
    "connection = sqlite3.connect(sys.argv[1])\n"
    "connection.execute('PRAGMA wal_autocheckpoint = 0')\n"
    "connection.execute('UPDATE aiteam_schema SET generation = ?', (int(sys.argv[2]),))\n"
    "connection.commit()\n"
    "os._exit(0)\n"
)


@pytest.mark.parametrize("index_left", [True, False], ids=["wal-and-index", "wal-without-index"])
async def test_a_later_generation_still_in_the_wal_is_refused_without_creating_files(tmp_path, index_left):
    """The generation a crashed newer start committed is only in the WAL. The look reads
    it whether or not the shared-memory index survived (a copy without it), and creates
    no file: a database copied without its -shm does not get one."""
    database = tmp_path / "aiteam.db"
    await _init(database)
    subprocess.run([sys.executable, "-c", _CRASHING_WRITER, str(database), str(READABLE_GENERATION + 1)], check=True)
    if not index_left:
        database.with_name(database.name + "-shm").unlink()
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)) as file_only:
        assert file_only.execute("SELECT generation FROM aiteam_schema").fetchone() == (SCHEMA_GENERATION,)
    before = file_state(database)
    with pytest.raises(SchemaTooNew):
        schema_generation.refuse_newer(database)
    assert file_state(database) == before


async def test_a_later_generation_recorded_after_the_look_still_stops_the_migration(tmp_path, monkeypatch):
    """The read-only look and the table creation are not one step: the check in the
    creating transaction refuses too, before any table is made."""
    database = tmp_path / "aiteam.db"
    _set_generation(database, READABLE_GENERATION + 1)
    monkeypatch.setattr(schema_generation, "refuse_newer", lambda database: None)
    with pytest.raises(SchemaTooNew):
        await _init(database)
    assert _tables(database) == {"aiteam_schema"}
    assert _read(database, "SELECT generation FROM aiteam_schema") == [(READABLE_GENERATION + 1,)]


async def test_an_older_generation_is_raised(tmp_path):
    database = tmp_path / "aiteam.db"
    await _init(database)
    _set_generation(database, SCHEMA_GENERATION - 1, written_by="1.0.0")
    await _init(database)
    assert _read(database, "SELECT generation, written_by FROM aiteam_schema") == [(SCHEMA_GENERATION, __version__)]


async def test_a_later_generation_this_code_reads_is_opened_and_keeps_its_record(tmp_path):
    """Taken back to this release after a later one raised the generation: opened as often
    as it takes, the database goes on saying which generation it is and what wrote it."""
    database = tmp_path / "aiteam.db"
    await _init(database)
    _set_generation(database, READABLE_GENERATION, written_by="1.99.0")
    for _ in range(2):
        await _init(database)
        assert _read(database, "SELECT generation, written_by FROM aiteam_schema") == [(READABLE_GENERATION, "1.99.0")]


def test_generation_2_is_these_columns_and_dictionaries():
    """A release that reads generation 2 reads this much. Another column or dictionary is
    one more thing it cannot read: generation 3."""
    compressible = {(table.name, column.name) for table in Base.metadata.sorted_tables for column in table.columns
                    if isinstance(column.type, (CompressedJSON, CompressedText))}
    assert READABLE_GENERATION == 2
    assert compressible == {("codex_usage_observations", "payload"), ("agent_activities", "input_summary"),
                            ("agent_activities", "output_summary")}
    assert set(DICTIONARIES) == {CODEX_USAGE_OBSERVATION}


@pytest.fixture
def released(tmp_path) -> Path:
    """The source root of v1.19.0, with the one module of it that holds the gate."""
    relative = "aiteam/storage/schema_generation.py"
    shown = subprocess.run(["git", "-C", str(ROOT), "show", f"v1.19.0:src/{relative}"], capture_output=True, text=True)
    if shown.returncode != 0:
        pytest.skip("v1.19.0 tag unavailable in this checkout")
    module = tmp_path / "v1.19.0" / relative
    module.parent.mkdir(parents=True)
    module.write_text(shown.stdout, encoding="utf-8")
    return tmp_path / "v1.19.0"


async def test_the_release_before_compressed_text_refuses_generation_2(tmp_path, released):
    """v1.19.0's own gate, run from its tag: it opens the database up to generation 1."""
    gate = ModuleType("released_schema_generation")
    exec((released / "aiteam/storage/schema_generation.py").read_text(encoding="utf-8"), gate.__dict__)  # noqa: S102
    database = tmp_path / "aiteam.db"
    await _init(database)
    gate.refuse_newer(database)
    _set_generation(database, 2, written_by="1.99.0")
    before = file_state(database)
    with pytest.raises(gate.SchemaTooNew, match="1.99.0"):
        gate.refuse_newer(database)
    assert file_state(database) == before
    schema_generation.refuse_newer(database)


def test_what_an_installation_can_open_is_read_from_its_source(released, tmp_path):
    """One that says how far it reads, and one from before that: as far as it writes."""
    assert upgrade.readable_generation(ROOT / "src") == READABLE_GENERATION
    assert upgrade.readable_generation(released) == 1
    assert upgrade.readable_generation(tmp_path) is None


def test_a_missing_file_is_not_created_by_the_look(tmp_path):
    schema_generation.refuse_newer(tmp_path / "absent.db")
    assert not (tmp_path / "absent.db").exists()
