"""Own each one-shot window job through its final database write."""

from __future__ import annotations

import asyncio
import logging

from aiteam.api import launch_arrivals
from aiteam.single_flight import KeyedSingleFlight
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchOutcome, SessionLaunch

from . import desktop_terminal, files, windows

logger = logging.getLogger(__name__)
_jobs = KeyedSingleFlight(
    label="session launch", recovery={"launch": "no retry; a window may already be open"},
)


async def _open(store: SessionLaunchStore, row: SessionLaunch, language: str, focus: bool) -> LaunchOutcome:
    try:
        folder = await files.prepare_files(row, language)
    except (OSError, ValueError):
        logger.warning("Could not prepare launch %s", row.id, exc_info=True)
        return LaunchOutcome(status="failed", reason="files_unavailable")
    try:
        if program := await asyncio.to_thread(desktop_terminal.program):
            return await desktop_terminal.open_window(row, store, program, focus=focus)
        return await windows.open_window(row, folder, focus=focus)
    except OSError:
        logger.warning("Could not write the launch script for %s", row.id, exc_info=True)
        return LaunchOutcome(status="failed", reason="files_unavailable")
    except Exception:  # noqa: BLE001 - do not issue a second command after an uncertain result
        logger.exception("Window result unavailable for launch %s", row.id)
        return LaunchOutcome(status="unknown", reason="open_failed")


async def _record(
    store: SessionLaunchStore, row: SessionLaunch, language: str, focus: bool,
) -> SessionLaunch:
    await store.create(row)
    launch_arrivals.note_pending()
    try:
        outcome = await _open(store, row, language, focus)
    except asyncio.CancelledError:
        await store.finish(row.id, LaunchOutcome(status="unknown", reason="interrupted"))
        raise
    saved = await store.finish(row.id, outcome)
    if saved.status == "failed":
        await files.cleanup_launch(row.id)
    return saved


async def submit(
    store: SessionLaunchStore, row: SessionLaunch, *, language: str, focus: bool,
) -> SessionLaunch:
    """The request owns only the receipt. Disconnecting cannot cancel the job."""
    receipt: asyncio.Future[SessionLaunch] = asyncio.get_running_loop().create_future()

    async def work() -> None:
        try:
            result = await _record(store, row, language, focus)
        except asyncio.CancelledError:
            receipt.cancel()
            raise
        except Exception as error:
            if receipt.cancelled():
                raise
            receipt.set_exception(error)
        else:
            if not receipt.cancelled():
                receipt.set_result(result)

    _jobs.submit(("launch", row.id), work)
    return await receipt


async def drain(timeout: float | None = None, *, leave_leftovers: bool = False) -> None:
    """Finish accepted work before the API releases its database."""
    await _jobs.drain(timeout, leave_leftovers=leave_leftovers)
