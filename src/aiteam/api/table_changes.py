"""Tell open pages which tables have new rows.

The events on the bus say what happened; not every write has one. This says what was
written, for every write aiteam.storage.table_writes tells of, so a page can refresh
exactly the queries that read those tables (dashboard/src/api/refreshRules.ts).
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
    waiting: set[str] = set()
    written = asyncio.Event()

    def gather(tables: frozenset[str]) -> None:
        waiting.update(tables)
        written.set()

    async def push() -> None:
        while True:
            await written.wait()
            await asyncio.sleep(gather_seconds)
            written.clear()
            message = WSTablesChanged(tables=sorted(waiting))
            waiting.clear()
            try:
                await ws_manager.broadcast_event(message)
            except Exception:  # noqa: BLE001 - the next writes are still told
                logger.warning("Could not tell the pages about changed tables", exc_info=True)

    stop = table_writes.subscribe(gather)
    # All of the sending is this one task: once it has ended, nothing is sent any more.
    pushing = asyncio.create_task(push(), name="table-change-feed")
    try:
        yield
    finally:
        stop()
        pushing.cancel()
        await asyncio.wait([pushing])
