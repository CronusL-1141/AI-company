"""A transaction that keeps the write lock for long is named in the log, with what took it so long."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time

import pytest
import pytest_asyncio
from sqlalchemy import text

from aiteam.storage import lock_hold
from aiteam.storage.connection import begin_write, get_session, unit_of_work
from aiteam.storage.engine_pool import engine_pool

LONG = 0.5


@pytest_asyncio.fixture
async def database(tmp_path, monkeypatch):
    path = tmp_path / "held.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE notes (body TEXT)")
    monkeypatch.setattr(lock_hold, "LONG_HOLD_SECONDS", LONG)
    url = f"sqlite+aiosqlite:///{path}"
    yield path, url
    await engine_pool.get_engine(url).dispose()


async def slow_read(session) -> None:
    connection = await (await session.connection()).get_raw_connection()
    await connection.driver_connection.create_function("pause", 1, time.sleep)
    await session.execute(text("SELECT pause(:seconds)"), {"seconds": LONG * 2})


def told(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == lock_hold.__name__]


@pytest.mark.asyncio
async def test_a_slow_statement_under_the_lock_is_named(database, caplog):
    _, url = database
    async with unit_of_work(begin_write, url) as session:
        await session.execute(text("INSERT INTO notes VALUES ('a')"))
        await slow_read(session)
    [line] = told(caplog)
    assert "SELECT pause" in line and "INSERT" not in line


@pytest.mark.asyncio
async def test_a_wait_outside_the_database_shows_as_time_not_spent_in_it(database, caplog):
    _, url = database
    async with get_session(url) as session:
        await session.execute(text("INSERT INTO notes VALUES ('a')"))  # takes the lock without begin_write
        await asyncio.sleep(LONG * 2)
    [line] = told(caplog)
    assert "0.0s of it in the database" in line


@pytest.mark.asyncio
async def test_reads_and_short_writes_and_waiting_for_the_lock_are_not_told(database, caplog):
    path, url = database
    async with get_session(url) as session:
        await slow_read(session)
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(LONG * 2, other.execute, ("ROLLBACK",))
    release.start()
    async with unit_of_work(begin_write, url) as session:  # waits for the other writer
        assert not other.in_transaction
        await session.execute(text("INSERT INTO notes VALUES ('b')"))
    release.join()
    other.close()
    assert told(caplog) == []


@pytest.mark.asyncio
async def test_a_snapshot_read_is_not_told_until_it_writes(database, caplog):
    _, url = database
    async with get_session(url) as session:
        await session.execute(text("BEGIN"))  # one snapshot for several reads; other writers go on
        await slow_read(session)
    assert told(caplog) == []
    async with get_session(url) as session:
        await session.execute(text("BEGIN"))
        await session.execute(text("INSERT INTO notes VALUES ('a')"))
        await slow_read(session)
    assert len(told(caplog)) == 1


@pytest.mark.asyncio
async def test_a_transaction_undone_is_told_and_the_next_starts_afresh(database, caplog):
    _, url = database
    caplog.set_level(logging.WARNING, lock_hold.__name__)
    with pytest.raises(RuntimeError):
        async with unit_of_work(begin_write, url):
            await asyncio.sleep(LONG * 2)
            raise RuntimeError("undone")
    async with get_session(url) as session:
        await session.execute(text("INSERT INTO notes VALUES ('c')"))
    assert len(told(caplog)) == 1
