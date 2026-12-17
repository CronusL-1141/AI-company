"""Open pages are told which tables were written, bursts as one message."""

from __future__ import annotations

import asyncio
import threading

from aiteam.api import table_changes
from aiteam.api.table_changes import table_change_feed
from aiteam.storage import table_writes


def _write(*tables: str) -> None:
    table_writes._tell(frozenset(tables))  # noqa: SLF001 - as a commit does, on any thread


async def test_a_burst_from_any_thread_is_one_message(monkeypatch):
    sent: asyncio.Queue = asyncio.Queue()
    monkeypatch.setattr(table_changes.ws_manager, "broadcast_event", sent.put)
    async with table_change_feed(gather_seconds=0.01):
        _write("tasks", "events")
        writer = threading.Thread(target=_write, args=("agents", "events"))
        writer.start()
        writer.join()
        message = await asyncio.wait_for(sent.get(), 5)
        assert (message.type, message.channel, message.tables) == ("changed", "tables", ["agents", "events", "tasks"])
        _write("teams")
        assert (await asyncio.wait_for(sent.get(), 5)).tables == ["teams"], "the next write starts a new message"


async def test_nothing_is_sent_once_the_feed_has_stopped(monkeypatch):
    """What was told just before the stop is on its way through the loop, or being gathered."""
    sent: list = []

    async def broadcast(message) -> None:
        sent.append(message.tables)

    monkeypatch.setattr(table_changes.ws_manager, "broadcast_event", broadcast)
    async with table_change_feed(gather_seconds=0.01):
        _write("teams")
        await asyncio.sleep(0)
        _write("tasks")
    _write("agents")
    await asyncio.sleep(0.05)
    assert sent == []


async def test_a_message_that_cannot_be_sent_is_logged_and_the_next_one_goes_out(monkeypatch, caplog):
    sent: asyncio.Queue = asyncio.Queue()

    async def broadcast(message) -> None:
        sent.put_nowait(message.tables)
        if message.tables == ["tasks"]:
            raise RuntimeError("gone")

    monkeypatch.setattr(table_changes.ws_manager, "broadcast_event", broadcast)
    async with table_change_feed(gather_seconds=0):
        _write("tasks")
        assert await asyncio.wait_for(sent.get(), 5) == ["tasks"]
        _write("teams")
        assert await asyncio.wait_for(sent.get(), 5) == ["teams"]
    assert "Could not tell the pages" in caplog.text
