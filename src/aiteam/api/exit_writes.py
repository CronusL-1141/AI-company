"""Exit-path database work that gives up on a locked database instead of waiting it out.

A timeout that cancels does not bound a write stuck on the SQLite lock. With
SQLAlchemy over aiosqlite the cancel reaches the statement on time, but the
cleanup it triggers (invalidating and closing the connection) is queued on the
connection's worker thread behind the statement that is waiting for the lock, so
the cancelled call returns only when the lock frees, up to the 30s busy timeout.
SQLite's busy wait does not stop for an interrupt either. os_restart_api gives
the old process 10s.

So the exit writes are waited for, not cancelled: past the budget they are left
running and the exit goes on. Stopping a background loop on the lifespan path is
the same case and goes through the same budget: the stop cancels the loop and
waits for it, and a loop whose write is waiting on the lock finishes its cancel
only when the lock frees. What is left would have been written, or would have
cleaned up, and the log says which.

Left work ends with the process. On the HTTP shutdown path os._exit follows. On
SIGTERM uvicorn's ``capture_signals`` re-raises the signal once ``serve()``
returns (uvicorn >= 0.29), which ends the process before ``asyncio.run`` would
cancel the leftovers and wait for them the same way; the SIGTERM case of
tests/integration/test_http_exit_bounds.py hangs if that changes.

A host that keeps the process does close the event loop with the leftovers in it
(TestClient's portal, ``asyncio.run`` after Ctrl-C): ``asyncio.Runner.close``
cancels them once more and waits until their statements return, at most the busy
timeout. That second cancel used to leave a connection's close waiting forever;
storage/engine_pool answers every stop of a connection, and
tests/unit/storage/test_cancelled_statement_close.py fails without that.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable

logger = logging.getLogger(__name__)

EXIT_WRITE_BUDGET_SECONDS = 2.0

# Steps left running past the budget; referenced so they are not collected mid-flight.
_abandoned: set[asyncio.Future] = set()


def _log_late_outcome(task: asyncio.Future) -> None:
    """Retrieve an abandoned step's outcome, so a late failure is logged, not warned about at GC."""
    if task.cancelled():
        return
    if task.exception() is not None:
        logger.debug("Abandoned exit step failed later: %r", task.exception())


async def write_or_abandon(
    steps: dict[str, Awaitable], timeout: float = EXIT_WRITE_BUDGET_SECONDS,
) -> list[str]:
    """Run the exit steps (writes, loop stops) concurrently for at most ``timeout``.

    Returns the names left running. Never raises: a failed step is logged and
    counted as done.
    """
    tasks = {asyncio.ensure_future(step): name for name, step in steps.items()}
    if not tasks:
        return []
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Exit step %s failed: %r", tasks[task], task.exception())
    abandoned = sorted(tasks[task] for task in pending)
    for task in pending:
        _abandoned.add(task)
        task.add_done_callback(_abandoned.discard)
        task.add_done_callback(_log_late_outcome)
    if abandoned:
        logger.warning(
            "Exit steps not done after %.1fs (database locked?), leaving them: %s",
            timeout, ", ".join(abandoned),
        )
    return abandoned
