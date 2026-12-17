"""A cancelled write gives the database back: lock free, pool whole, rows all or none.

A statement that returns rows and is cancelled before they are read leaves its cursor in
the CancelledError's traceback, a reference cycle. SQLite keeps a connection closed with
an unfinished statement open, transaction and write lock included, so every writer met
"database is locked" until the garbage collector happened to run. These tests switch the
collector off: what they check must not depend on it.
"""

from __future__ import annotations

import asyncio
import gc
import random
import socket
import sqlite3
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import anyio
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from aiteam.api.middleware import InputGuardrailMiddleware, SQLiteConcurrencyMiddleware
from aiteam.storage import sqlite_connection
from aiteam.storage.connection import begin_write, get_engine, get_session, unit_of_work

# How long a statement or an outside lock lasts when nothing ends it sooner: past every
# bound checked here, short enough for a run without the fix to finish.
HELD_SECONDS = 4.0
# A cancelled call waits for nothing: all of this is what a loaded machine may add.
CANCEL_RETURNS_WITHIN = 2.5
EVENT_TIMEOUT = 20.0

RUNNING_ROWS = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE still_running(i))"


class _OtherWriter:
    """Another connection holding the write lock, for at most HELD_SECONDS."""

    def __init__(self, path: Path) -> None:
        self._connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._connection.execute("BEGIN IMMEDIATE")
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._hold)
        self._thread.start()

    def _hold(self) -> None:
        self._release.wait(HELD_SECONDS)
        self._connection.execute("ROLLBACK")

    @property
    def holds(self) -> bool:
        return self._connection.in_transaction

    def done(self) -> None:
        self._release.set()
        self._thread.join()
        self._connection.close()


class _Database:
    """A database whose statements say when they start to run, and can be held there."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.url = f"sqlite+aiosqlite:///{path}"
        self.running = threading.Event()
        self.cancelled_at = 0.0
        self.threads: list[threading.Thread] = []
        self._starts: dict[str, Callable[[], object]] = {}
        self._until: float | None = None
        with closing(sqlite3.connect(path)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE writes (x INTEGER)")
        # First of the connect listeners: the pragmas the engine pool sets are seen too.
        event.listen(get_engine(self.url).sync_engine, "connect", self._instrument, insert=True)

    def _instrument(self, adapted, _record) -> None:
        self.threads.append(adapted.driver_connection._thread)  # noqa: SLF001
        adapted.run_async(lambda driver: driver.create_function("still_running", 1, self._still_running))
        adapted.run_async(lambda driver: driver.set_trace_callback(self._traced))

    def _still_running(self, _row: int) -> bool:
        if self._until is None:
            self._until = time.monotonic() + HELD_SECONDS
            self.running.set()
        time.sleep(0.05)  # SQLite looks for an interrupt between rows: the statement ends a moment after it
        return time.monotonic() < self._until

    def _traced(self, sql: str) -> None:
        for part in [part for part in self._starts if part in sql]:
            self._starts.pop(part)()

    def when_starts(self, part: str, call: Callable[[], object]) -> None:
        """Run ``call`` on the connection's thread as a statement containing ``part`` starts to run."""
        self._starts[part] = call

    # Moments: each takes the cancel and issues it when its time comes.

    async def while_running(self, cancel: Callable[[], object]) -> None:
        """Once the work has set ``running``, with its statement still in flight."""
        assert await asyncio.to_thread(self.running.wait, EVENT_TIMEOUT), "the write never got there"
        self.cancelled_at = time.monotonic()
        cancel()

    async def before_its_result(self, cancel: Callable[[], object], statement: str = "/* unread */") -> None:
        """As ``statement`` starts to run: the event loop gets the cancel just ahead of the
        statement's result, which nobody reads any more."""
        def issue() -> None:
            self.cancelled_at = time.monotonic()
            cancel()

        loop = asyncio.get_running_loop()
        self.when_starts(statement, lambda: loop.call_soon_threadsafe(issue))

    def rows(self) -> list[int]:
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as con:
            return sorted(row[0] for row in con.execute("SELECT x FROM writes"))

    def _probe(self, probe: Callable[[sqlite3.Connection], bool]) -> bool:
        """``probe`` from another connection that waits for nothing; False while the database is busy."""
        with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as con:
            try:
                return probe(con)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                    raise
                return False

    def unlocked(self) -> bool:
        return self._probe(lambda con: con.execute("BEGIN IMMEDIATE") is not None)  # closing ends it

    def nothing_reads(self) -> bool:
        """Whether the WAL can be emptied, which an open read transaction prevents."""
        return self._probe(lambda con: con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0)


@pytest.fixture
def no_collector():
    gc.collect()
    gc.disable()
    yield
    gc.enable()
    gc.collect()


@pytest.fixture
async def db(tmp_path, no_collector):
    database = _Database(tmp_path / "cancel.db")
    yield database
    await get_engine(database.url).dispose()


@asynccontextmanager
async def _in_get_session(url: str) -> AsyncGenerator[AsyncSession, None]:
    async with get_session(url) as session:
        yield session


@asynccontextmanager
async def _in_begin_write(url: str) -> AsyncGenerator[AsyncSession, None]:
    async with get_session(url) as session:
        await begin_write(session)
        yield session


@asynccontextmanager
async def _in_unit_of_work(url: str) -> AsyncGenerator[AsyncSession, None]:
    async def take_lock(session: AsyncSession) -> None:
        await session.execute(text("BEGIN IMMEDIATE"))

    async with unit_of_work(take_lock, url), get_session(url) as nested:
        yield nested


@asynccontextmanager
async def _in_engine_begin(url: str) -> AsyncGenerator[AsyncConnection, None]:
    async with get_engine(url).begin() as connection:
        await connection.execute(text("BEGIN IMMEDIATE"))
        yield connection


WRITE_PATHS = {
    "get_session": _in_get_session, "begin_write": _in_begin_write,
    "unit_of_work": _in_unit_of_work, "engine_begin": _in_engine_begin,
}

Work = Callable[[], Awaitable[None]]
Moment = Callable[[Callable[[], object]], Awaitable[None]]


async def _cancel_anyio_scope(work: Work, moment: Moment) -> None:
    """Cancelled the way Starlette and the MCP server do: again at every await until it is out."""
    async with anyio.create_task_group() as group:
        group.start_soon(work)
        await moment(group.cancel_scope.cancel)
    assert group.cancel_scope.cancelled_caught


async def _cancel_task(work: Work, moment: Moment) -> None:
    """Cancelled once, the way asyncio.timeout, asyncio.wait_for and a stopping loop do."""
    task = asyncio.create_task(work())
    await moment(task.cancel)
    await asyncio.wait([task])
    assert task.cancelled()


every_cancel = pytest.mark.parametrize(
    "cancel", [_cancel_anyio_scope, _cancel_task], ids=["anyio_scope", "task"])
every_path = pytest.mark.parametrize("path", WRITE_PATHS.values(), ids=WRITE_PATHS)


async def _becomes(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + CANCEL_RETURNS_WITHIN
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def _assert_database_is_back(db: _Database, *, rows: list[int]) -> None:
    pool = get_engine(db.url).pool
    assert await _becomes(db.unlocked), "the write lock is still held"
    assert await _becomes(db.nothing_reads), "a read transaction is still open"
    assert await _becomes(lambda: pool.checkedout() == 0), "a pool slot was not given back"
    assert db.rows() == rows
    async with get_session(db.url) as session:
        await session.execute(text("INSERT INTO writes VALUES (100)"))
    assert db.rows() == sorted([*rows, 100])
    # One thread per live connection; a pooled slot whose connection was discarded has none.
    assert await _becomes(lambda: sum(thread.is_alive() for thread in db.threads) <= pool.checkedin()), (
        "a discarded connection's thread is left over")


async def _assert_cancelled(db: _Database, *, rows: list[int]) -> None:
    assert time.monotonic() - db.cancelled_at < CANCEL_RETURNS_WITHIN
    await _assert_database_is_back(db, rows=rows)


@every_cancel
@every_path
async def test_cancelled_while_a_statement_runs(db, path, cancel):
    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))
            await session.execute(text(f"{RUNNING_ROWS} SELECT max(i) FROM n"))

    await cancel(work, db.while_running)
    await _assert_cancelled(db, rows=[])


@every_cancel
@every_path
async def test_cancelled_before_the_rows_are_read(db, path, cancel):
    """The statement has run; what is left of it is the cursor in the traceback."""
    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))
            await session.execute(text("SELECT x FROM writes /* unread */"))

    await cancel(work, db.before_its_result)
    await _assert_cancelled(db, rows=[])


@every_cancel
async def test_cancelled_before_the_returned_rows_of_a_write_are_read(db, cancel):
    """INSERT/UPDATE ... RETURNING both writes and has rows to read, so one statement is enough."""
    async def work() -> None:
        async with get_session(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1) RETURNING x /* unread */"))

    await cancel(work, db.before_its_result)
    await _assert_cancelled(db, rows=[])


@every_cancel
async def test_cancelled_while_a_cursor_closes_stays_a_cancellation(db, cancel, monkeypatch):
    """SQLAlchemy 2.1 closes a cursor after its statement, and goes on to roll back on the
    same connection if that is cancelled: with the connection gone, an error took the
    place of the cancellation, and asyncio.timeout raised that instead of TimeoutError."""
    close, has_run = aiosqlite.Cursor.close, threading.Event()

    async def work() -> None:
        async with get_session(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))
            await session.execute(text("SELECT x FROM writes /* closing */"))
            await asyncio.sleep(EVENT_TIMEOUT)

    async def as_the_cursor_closes(issue: Callable[[], object]) -> None:
        async def cancelled_close(cursor: aiosqlite.Cursor) -> None:
            if has_run.is_set():
                has_run.clear()
                db.cancelled_at = time.monotonic()
                asyncio.get_running_loop().call_soon(issue)
            await close(cursor)

        monkeypatch.setattr(aiosqlite.Cursor, "close", cancelled_close)
        db.when_starts("/* closing */", has_run.set)

    await cancel(work, as_the_cursor_closes)
    await _assert_cancelled(db, rows=[])


@every_cancel
async def test_cancelled_while_a_new_connection_is_set_up(db, cancel):
    """The pool forgets a connection that fails before its first use, so nobody else ends it."""
    async def work() -> None:
        async with get_session(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))

    await cancel(work, lambda issue: db.before_its_result(issue, "PRAGMA journal_mode"))
    assert len(db.threads) == 1
    await _assert_cancelled(db, rows=[])


@every_cancel
@every_path
async def test_cancelled_while_waiting_for_the_write_lock(db, path, cancel):
    """SQLite's lock wait cannot be interrupted; the caller leaves it behind."""
    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))

    db.when_starts("INSERT" if path is _in_get_session else "BEGIN IMMEDIATE", db.running.set)
    writer = _OtherWriter(db.path)
    try:
        await cancel(work, db.while_running)
        assert writer.holds, "the cancelled call waited the other writer out"
    finally:
        writer.done()
    await _assert_cancelled(db, rows=[])


@every_cancel
@every_path
async def test_cancelled_between_statements(db, path, cancel):
    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))
            db.running.set()
            await asyncio.sleep(EVENT_TIMEOUT)

    await cancel(work, db.while_running)
    await _assert_cancelled(db, rows=[])


@every_cancel
@every_path
async def test_cancelled_during_the_commit_keeps_the_write(db, path, cancel):
    """A COMMIT handed to the connection runs to its end: all of the write, never part of it."""
    finish = threading.Event()

    def hold() -> None:
        db.running.set()
        finish.wait(HELD_SECONDS)

    async def work() -> None:
        async with path(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (1)"))
            await session.execute(text("INSERT INTO writes VALUES (2)"))

    db.when_starts("COMMIT", hold)
    await cancel(work, db.while_running)
    finish.set()
    await _assert_cancelled(db, rows=[1, 2])


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_wait_left_behind_by_a_closed_loop_does_not_keep_the_lock(tmp_path, no_collector):
    """An in-process host (TestClient, asyncio.run) may close the loop while the cancelled
    write still waits. It then gets the lock with nobody left to tell."""
    db = _Database(tmp_path / "closed-loop.db")
    db.when_starts("BEGIN IMMEDIATE", db.running.set)

    async def work() -> None:
        async with get_session(db.url) as session:
            await begin_write(session)

    writer = _OtherWriter(db.path)
    try:
        asyncio.run(_cancel_task(work, db.while_running))
        assert writer.holds, "the cancelled call waited the other writer out"
    finally:
        writer.done()
    for thread in db.threads:
        thread.join(EVENT_TIMEOUT)
        assert not thread.is_alive()
    assert db.unlocked()


async def test_a_deadline_on_a_bounded_lock_wait_stays_a_timeout(db):
    """begin_write(wait_s=...) changes busy_timeout and puts it back; with its connection
    gone there is nothing to put back, and trying replaced the cancellation with an error."""
    writer = _OtherWriter(db.path)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1), get_session(db.url) as session:
                await begin_write(session, wait_s=HELD_SECONDS)
    finally:
        writer.done()
    await _assert_database_is_back(db, rows=[])


async def test_a_bounded_lock_wait_that_fails_leaves_the_connection_as_it_was(db):
    writer = _OtherWriter(db.path)
    try:
        async with get_session(db.url) as session:
            with pytest.raises(OperationalError, match="database is locked"):
                await begin_write(session, wait_s=0.01)
            assert (await session.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30_000
    finally:
        writer.done()


async def test_a_driver_older_than_declared_still_opens_the_database(tmp_path, monkeypatch, caplog):
    """The code can be newer than its dependencies: pip failed, or the update ran offline."""
    monkeypatch.setattr(sqlite_connection, "aiosqlite", SimpleNamespace(Connection=object, __version__="0.21.0"))
    url = f"sqlite+aiosqlite:///{tmp_path / 'old-driver.db'}"
    async with get_session(url) as session:
        await session.execute(text("CREATE TABLE writes (x INTEGER)"))
    async with get_session(url) as session:
        assert (await session.execute(text("SELECT count(*) FROM writes"))).scalar_one() == 0
    await get_engine(url).dispose()
    assert "aiosqlite 0.21.0 is too old" in caplog.text


def _writing_app(db: _Database) -> FastAPI:
    """Two writing routes behind the API's own middleware."""
    app = FastAPI()
    app.add_middleware(InputGuardrailMiddleware)
    app.add_middleware(SQLiteConcurrencyMiddleware, max_concurrent=5, queue_timeout=30.0)

    @app.post("/api/stream")
    async def stream() -> StreamingResponse:
        async def body() -> AsyncGenerator[str, None]:
            async with get_session(db.url) as session:
                await begin_write(session)
                await session.execute(text("INSERT INTO writes VALUES (1)"))
                await session.execute(text(f"{RUNNING_ROWS} SELECT max(i) FROM n"))
            yield "written"
        return StreamingResponse(body())

    @app.post("/api/write")
    async def write() -> dict:
        async with get_session(db.url) as session:
            await session.execute(text("INSERT INTO writes VALUES (2)"))
        return {"success": True}

    return app


@asynccontextmanager
async def _served(app: FastAPI) -> AsyncGenerator[int, None]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            await serving


async def _post(port: int, path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    return reader, writer


async def test_a_client_leaving_mid_write_does_not_lock_out_the_next_request(db):
    """A streamed response is what Starlette cancels when its client goes."""
    async with _served(_writing_app(db)) as port:
        _, leaving = await _post(port, "/api/stream")
        assert await asyncio.to_thread(db.running.wait, EVENT_TIMEOUT), "the write never got there"
        leaving.close()
        reader, staying = await _post(port, "/api/write")
        async with asyncio.timeout(CANCEL_RETURNS_WITHIN):
            response = await reader.read()
        staying.close()
    assert response.startswith(b"HTTP/1.1 200"), response
    assert db.rows() == [2]


STORM_WRITERS = 48  # three times what the pool holds: a lock or slot that is not given back stops them all
STORM_ROUNDS = 12
STORM_DEADLINE = 90.0
# Where a write is cancelled: as a step is handed to the connection, or as its statement
# starts to run there, which leaves its rows unread. Events, not milliseconds: a slow
# machine meets the same windows.
STORM_HANDED = ("begin", "insert", "read", "commit")
STORM_STARTED = ("insert runs", "read runs")


async def _storm(db: _Database, *, writers: int, rounds: int, seed: int) -> dict[str, int]:
    """Concurrent writers of two rows each, about half of them cancelled at a random step.

    Returns how many were cancelled at each step.
    """
    rng = random.Random(seed)
    loop = asyncio.get_running_loop()
    cancelled = dict.fromkeys((*STORM_HANDED, *STORM_STARTED), 0)

    async def write_pair(key: int, path, before: Callable[[str], None]) -> None:
        before("begin")
        async with path(db.url) as session:
            before("insert")
            await session.execute(text(
                f"INSERT INTO writes VALUES ({key}), ({key}) RETURNING x /* {key} insert runs */"))
            before("read")
            await session.execute(text(f"SELECT x FROM writes WHERE x = {key} /* {key} read runs */"))
            before("commit")

    async def one(key: int) -> None:
        path = rng.choice(list(WRITE_PATHS.values()))
        victim = rng.choice([*cancelled, *[None] * len(cancelled)])
        if victim is None:
            await write_pair(key, path, lambda _step: None)
            assert db.rows().count(key) == 2
            return
        cancels: list[Callable[[], object]] = []

        def cancel_at(step: str) -> None:
            if step == victim:
                loop.call_soon(cancels[0])

        async def moment(cancel: Callable[[], object]) -> None:
            cancels.append(cancel)
            if victim in STORM_STARTED:
                db.when_starts(f"/* {key} {victim} */", lambda: loop.call_soon_threadsafe(cancel))

        await rng.choice([_cancel_anyio_scope, _cancel_task])(lambda: write_pair(key, path, cancel_at), moment)
        cancelled[victim] += 1
        assert db.rows().count(key) in ((0, 2) if victim == "commit" else (0,)), victim

    async def writer(index: int) -> None:
        for turn in range(rounds):
            await one(index * rounds + turn)

    async with asyncio.timeout(STORM_DEADLINE), asyncio.TaskGroup() as group:
        for index in range(writers):
            group.create_task(writer(index))
    return cancelled


async def test_writers_cancelled_at_random_leave_nothing_behind(db):
    cancelled = await _storm(db, writers=STORM_WRITERS, rounds=STORM_ROUNDS, seed=20261216)
    assert all(cancelled.values()), cancelled
    await _assert_database_is_back(db, rows=db.rows())
