"""A statement cancelled twice while in flight must not leave the event loop unable to close.

The lifespan exit leaves steps still waiting on the database at the exit budget
(api/exit_writes). In an in-process host (TestClient's portal, asyncio.run after
Ctrl-C) the loop is then closed with them still running, and asyncio.Runner.close
cancels every task once more and waits for all of them. A statement cancelled once
(the loop's stop) has its connection closed behind it; the second cancel makes
SQLAlchemy stop the connection's worker thread outright, and the close still
waiting then asked aiosqlite to stop the thread again. The thread ends at the first
stop, so the second one was never answered and Runner.close waited forever: the
full suite once hung 12 hours in TestClient.__exit__.
"""

from __future__ import annotations

import asyncio
import gc
import threading

import pytest
from sqlalchemy import text

from aiteam.storage.engine_pool import EnginePool

# Seconds a closing loop may take before the test calls it stuck; a close that works
# takes milliseconds.
CLOSE_LIMIT = 10.0


async def _until(condition, what: str) -> None:
    """Let the loop run until ``condition()`` holds; callbacks only, so no time passes."""
    for _ in range(10_000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"never reached: {what}")


# The cancelled statement's connection never goes back to the pool; collected here, not in a later test.
@pytest.mark.filterwarnings("ignore:The garbage collector is trying to clean up non-checked-in connection")
def test_loop_close_ends_a_statement_cancelled_twice(tmp_path):
    pool = EnginePool()
    url = f"sqlite+aiosqlite:///{tmp_path / 'cancel.db'}"
    in_flight, release = threading.Event(), threading.Event()
    driver = []

    def held() -> int:
        """A statement that stays in flight until the test lets it go."""
        in_flight.set()
        release.wait(CLOSE_LIMIT * 3)
        return 1

    async def statement() -> None:
        async with pool.get_engine(url).connect() as conn:
            connection = (await conn.get_raw_connection()).driver_connection
            driver.append(connection)
            await connection.create_function("held", 0, held)
            await conn.execute(text("SELECT held()"))

    async def release_when_the_loop_closes() -> None:
        """Cancelled by Runner.close with the rest: lets the statement end, then waits for its thread."""
        try:
            await asyncio.Event().wait()
        finally:
            release.set()
            await asyncio.to_thread(driver[0]._thread.join, CLOSE_LIMIT)  # noqa: SLF001

    def queued_behind_statement() -> int:
        return driver[0]._tx.qsize()  # noqa: SLF001 - work waiting behind the held statement

    async def leave_a_statement_cancelled_twice() -> None:
        task = asyncio.create_task(statement())
        assert await asyncio.to_thread(in_flight.wait, CLOSE_LIMIT), "the statement never started"
        task.cancel()  # a loop's stop(): the connection's close is queued behind the statement
        await _until(lambda: queued_behind_statement() >= 1, "the close queued behind the statement")
        task.cancel()  # a second cancel: the connection's thread is told to stop
        await _until(lambda: queued_behind_statement() >= 2, "the stop queued behind the statement")
        asyncio.create_task(release_when_the_loop_closes())
        # Returns with the statement still in flight; Runner.close cancels what is left.

    def run() -> None:
        with asyncio.Runner() as runner:
            runner.run(leave_a_statement_cancelled_twice())

    # A daemon thread: a loop that never closes must not keep the test process alive.
    closer = threading.Thread(target=run, name="loop-close", daemon=True)
    closer.start()
    closer.join(CLOSE_LIMIT)
    release.set()
    assert not closer.is_alive(), "closing the event loop waits forever on a statement cancelled twice"
    assert not driver[0]._thread.is_alive(), "the connection's thread outlived the loop"  # noqa: SLF001
    driver.clear()
    gc.collect()
