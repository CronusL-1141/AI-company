"""Subscribers learn of what is in the database, and no write ever notices them.

Every test that expects to be told reads the rows over another connection at that
moment: being told before the rows can be read is being told too early, since a page
that then refetches keeps the old answer.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import insert, text, update
from sqlalchemy.exc import IntegrityError

import aiteam
from aiteam.storage import table_writes
from aiteam.storage.connection import close_db, get_engine, get_session, savepoint, unit_of_work
from aiteam.storage.models import PhaseModel, ProjectModel, TeamModel
from aiteam.storage.repository import StorageRepository
from tests.unit.storage.test_cancelled_write import _Database, every_cancel

PHASE = {"project_id": "p", "name": "phase"}


class _Told:
    """What a subscriber was told, and the rows another connection could read at that time."""

    def __init__(self, path: Path, counted: str = "phases") -> None:
        self._path, self._counted = path, counted
        self.tables: list[set[str]] = []
        self.rows: list[int] = []

    def __call__(self, tables: frozenset[str]) -> None:
        with closing(sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)) as con:
            self.rows.append(con.execute(f"SELECT count(*) FROM {self._counted}").fetchone()[0])
        self.tables.append(set(tables))

    async def so_far(self) -> list[set[str]]:
        await asyncio.sleep(0)  # the subscriber is called by the loop, not by the writer
        return self.tables


@pytest.fixture
async def repo(tmp_path, migrated_db) -> AsyncIterator[StorageRepository]:
    repo = StorageRepository(db_url=migrated_db(tmp_path / 'writes.sqlite'))
    await repo.init_db()
    yield repo
    await close_db()


@pytest.fixture
async def told(repo, tmp_path) -> AsyncIterator[_Told]:
    told = _Told(tmp_path / "writes.sqlite")
    stop = table_writes.subscribe(told)
    yield told
    stop()


async def _add_phase(session, phase_id: str = "phase") -> None:
    await session.execute(insert(PhaseModel).values(id=phase_id, **PHASE))


async def test_a_unit_of_work_is_told_once_for_all_it_wrote(repo, told):
    async with unit_of_work(_add_phase, repo.db_url):
        team = await repo.create_team("team", "coordinate")
        await repo.create_agent(team.id, "one", "builder")
        assert await told.so_far() == [], "not before the commit"
    [tables] = await told.so_far()
    assert {"phases", "teams", "agents"} <= tables
    assert told.rows == [1], "whoever is told can read the rows"


async def test_reading_and_matching_nothing_is_no_write(repo, told):
    await repo.list_teams()
    nobody = TeamModel.id == "missing"
    async with get_session(repo.db_url) as session:
        await session.execute(text("UPDATE teams SET name = 'x' WHERE id = 'missing'"))
        await session.execute(text("DELETE FROM teams"))
        renamed = await session.execute(update(TeamModel).where(nobody).values(name="x").returning(TeamModel.id))
        assert renamed.all() == []
    assert await told.so_far() == []


async def test_a_write_that_returns_its_rows_is_told(repo, told):
    async with get_session(repo.db_url) as session:
        await session.execute(insert(PhaseModel).values(id="phase", **PHASE).returning(PhaseModel.id))
    assert (await told.so_far(), told.rows) == ([{"phases"}], [1])


async def test_what_is_rolled_back_is_not_told_then_or_later(repo, told):
    with pytest.raises(RuntimeError):
        async with get_session(repo.db_url) as session:
            await _add_phase(session)
            raise RuntimeError
    async with get_session(repo.db_url) as session:
        await _add_phase(session)
        await session.rollback()
    async with get_session(repo.db_url) as session:
        await _add_phase(session)
        await session.rollback()
        session.add(TeamModel(id="t", name="team", mode="coordinate"))
    assert (await told.so_far(), told.rows) == ([{"teams"}], [0])


@pytest.mark.parametrize("nested_by", ["savepoint", "get_session"])
async def test_a_part_that_is_undone_is_left_out_and_the_rest_is_told(repo, told, nested_by):
    async with unit_of_work(_add_phase, repo.db_url) as session:
        def part():
            return savepoint(session) if nested_by == "savepoint" else get_session(repo.db_url)

        async with part():
            session.add(TeamModel(id="kept", name="kept", mode="coordinate"))
        with pytest.raises(LookupError):
            async with part():
                await session.execute(insert(ProjectModel).values(id="undone", name="undone"))
                raise LookupError
    assert (await told.so_far(), told.rows) == ([{"phases", "teams"}], [1])
    assert [project.name for project in await repo.list_projects()] == []


async def test_a_commit_the_database_refuses_is_not_told(repo, told):
    async with get_engine(repo.db_url).begin() as con:
        await con.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
        await con.execute(text(
            "CREATE TABLE child (p INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)"))
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        async with get_session(repo.db_url) as session:
            await session.execute(text("PRAGMA foreign_keys = ON"))
            await session.execute(text("INSERT INTO child VALUES (1)"))
    assert await told.so_far() == []


@every_cancel
@pytest.mark.parametrize("path", [get_session, lambda url: unit_of_work(_no_first_write, url)],
                         ids=["get_session", "unit_of_work"])
async def test_a_commit_cancelled_under_way_is_told_once_it_is_done(tmp_path, monkeypatch, path, cancel):
    """The COMMIT runs to its end with nobody waiting for it. Told at the cancellation
    alone, a page would fetch the old rows and hear nothing more."""
    db = _Database(tmp_path / "cancel.db")
    told = _Told(db.path, "writes")
    monkeypatch.setattr(table_writes, "UNOBSERVED_COMMIT_TOLD_AFTER", (0.0, 0.3))
    stop = table_writes.subscribe(told)
    finish = threading.Event()

    def hold() -> None:
        db.running.set()
        finish.wait(5)

    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))

    try:
        db.when_starts("COMMIT", hold)
        await cancel(work, db.while_running)
        async with asyncio.timeout(5):
            while len(told.tables) < 1:
                await asyncio.sleep(0.01)
            assert told.rows == [0], "the COMMIT is still held"
            finish.set()
            while len(told.tables) < 2:
                await asyncio.sleep(0.01)
    finally:
        finish.set()
        stop()
        await get_engine(db.url).dispose()
    assert (told.tables, told.rows) == ([{"writes"}] * 2, [0, 1])


async def _no_first_write(_session) -> None: ...


async def test_a_cancelled_statement_is_not_told_and_stays_a_cancellation(repo, told):
    async def work() -> None:
        async with get_session(repo.db_url) as session:
            await _add_phase(session)
            await asyncio.sleep(30)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await work()
    assert await told.so_far() == []


@pytest.mark.parametrize("subscriber", ["raises", "is slow", "has a closed loop"])
async def test_a_write_never_notices_its_subscribers(repo, told, subscriber, caplog):
    """A subscriber is called by its own loop, when the write has given its connection back."""
    pool, seen = get_engine(repo.db_url).pool, []

    def listener(_tables: frozenset[str]) -> None:
        seen.append(("connections in use", pool.checkedout()))
        if subscriber == "is slow":
            time.sleep(0.2)
        raise LookupError("a subscriber's own trouble")

    async def subscribe():
        return table_writes.subscribe(listener)

    if subscriber == "has a closed loop":
        stop = await asyncio.to_thread(lambda: asyncio.run(subscribe()))
    else:
        stop = await subscribe()
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: seen.append(type(context["exception"])))
    try:
        async with get_session(repo.db_url) as session:
            await _add_phase(session)
        assert await told.so_far() == [{"phases"}], "the other subscriber is told"
    finally:
        stop()
        asyncio.get_running_loop().set_exception_handler(None)
    if subscriber == "has a closed loop":
        assert seen == [] and "Could not tell of the writes to ['phases']" in caplog.text
    else:
        assert seen == [("connections in use", 0), LookupError]


async def test_a_write_that_cannot_be_noted_is_made_all_the_same(repo, told, monkeypatch, caplog):
    def broken(*_args) -> None:
        raise LookupError

    monkeypatch.setattr(table_writes.WrittenTables, "note", broken)
    await repo.create_project("made", root_path="/fixture/made")
    assert [project.name for project in await repo.list_projects()] == ["made"]
    assert await told.so_far() == [] and "A write was not noted" in caplog.text


@pytest.mark.parametrize("statement", [
    "INSERT INTO schema_probe VALUES (1)", "insert or ignore into schema_probe values (2)",
    'REPLACE INTO "schema_probe" VALUES (3)', "UPDATE OR IGNORE schema_probe SET n = 4",
    "\n  DELETE FROM schema_probe WHERE n = 0",
])
async def test_a_write_in_plain_sql_names_its_table(repo, told, statement):
    async with get_engine(repo.db_url).begin() as con:
        await con.execute(text("CREATE TABLE schema_probe (n INTEGER)"))
        await con.execute(text("INSERT INTO schema_probe VALUES (0)"))
    async with get_session(repo.db_url) as session:
        await (await session.connection()).exec_driver_sql(statement)
    assert await told.so_far() == [{"schema_probe"}]


async def test_many_rows_in_one_statement_are_a_write(repo, told):
    async with get_session(repo.db_url) as session:
        await session.execute(insert(PhaseModel), [{"id": name, **PHASE} for name in ("one", "two")])
    assert (await told.so_far(), told.rows) == ([{"phases"}], [2])


# Transactions on a bare connection of the pool, whose writes are told to nobody.
UNTOLD = {
    "storage/connection.py": "creates the tables, at startup",
    "sync/changelog.py": "installs the triggers, at startup",
    "api/deps.py": "records this node and rebuilds an old table, at startup",
    "storage/account_monitor.py": "creates its table",
    "storage/account_usage.py": "creates its tables",
    "storage/codex_exec_launch.py": "creates its table",
    "storage/codex_usage_journal.py": "creates its tables",
    "storage/external_exec.py": "creates its table",
    "sync/conflicts.py": "sync_conflicts, which no page follows",
    "sync/feed.py": "prunes the change log, which no page shows",
    "sync/operations.py": "the sync clock, which no page shows",
}


def test_every_other_way_to_commit_is_accounted_for():
    """get_session and unit_of_work tell of their commits. Anything else that commits
    through the pool belongs in UNTOLD, with the reason no open page needs to hear of it."""
    source = Path(aiteam.__file__).parent
    bare = re.compile(r"(?:get_engine\([^)]*\)|\bengine)\.begin\(|\b(?:conn|connection)\.commit\(")
    found = {
        path.relative_to(source).as_posix() for path in source.rglob("*.py")
        if "create_async_engine" in (code := path.read_text(encoding="utf-8")) or "get_engine" in code
        or "AsyncEngine" in code
        if bare.search(code)
    }
    assert found == UNTOLD.keys()
    commits = {path.relative_to(source).as_posix() for path in source.rglob("*.py")
               if "session.commit(" in path.read_text(encoding="utf-8")}
    assert commits == {"storage/connection.py"}
