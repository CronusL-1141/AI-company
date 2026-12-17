"""Tell open pages which tables have new rows.

The events on the bus say what happened; not every write has one. This says what was
written, for every write of this process (aiteam.storage.table_writes), so a page can
refresh exactly the queries that read those tables (dashboard/src/api/refreshRules.ts).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from aiteam.api.ws.manager import ws_manager
from aiteam.api.ws.protocol import WSTablesChanged
from aiteam.storage import table_writes

logger = logging.getLogger(__name__)

# Writes this close together are told in one message.
GATHER_SECONDS = 0.2


@asynccontextmanager
async def table_change_feed(gather_seconds: float = GATHER_SECONDS) -> AsyncGenerator[None, None]:
    """Push the tables written while this is open to the connected pages."""
    loop = asyncio.get_running_loop()
    waiting: set[str] = set()
    sending: set[asyncio.Task[None]] = set()

    def gather(tables: frozenset[str]) -> None:
        if not waiting:
            loop.call_later(gather_seconds, send)
        waiting.update(tables)

    def send() -> None:
        message = WSTablesChanged(tables=sorted(waiting))
        waiting.clear()
        task = loop.create_task(ws_manager.broadcast_event(message))
        sending.add(task)
        task.add_done_callback(finished)

    def finished(task: asyncio.Task[None]) -> None:
        sending.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.warning("Could not tell the pages about changed tables", exc_info=error)

    # The writer may run on another thread, with its own event loop.
    stop = table_writes.subscribe(lambda tables: loop.call_soon_threadsafe(gather, tables))
    try:
        yield
    finally:
        stop()
        for task in list(sending):
            task.cancel()
