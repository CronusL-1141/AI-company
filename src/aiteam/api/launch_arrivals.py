"""Match live hook observations to launches recorded on this machine."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from uuid import UUID

from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import HarnessId, LaunchHost, SessionLaunch

logger = logging.getLogger(__name__)

EVENTS = ("SessionStart", "UserPromptSubmit")
# A missed Codex SessionStart can be recovered by the prompt job, which runs
# independently of the notice response and can wait out normal write contention.
_START_LOCK_WAIT_S = 0.15
_db_url: str | None = None
_pending = False
_revision = 0


def note_pending() -> None:
    """Called after a launch row commits, before its window can report a hook."""
    global _pending, _revision
    _pending = True
    _revision += 1


async def start(repo: StorageRepository, *, recover: bool = True) -> None:
    """Recover the pending hint after the storage schema is ready."""
    global _db_url
    _db_url = repo.db_url
    store = SessionLaunchStore(_db_url)
    if recover:
        await store.recover_interrupted()
    note_pending()
    await _clear_if_idle(store)


def might_be_pending(repo: StorageRepository) -> bool:
    """Whether this local API process could still have an unbound launch."""
    return _pending and repo.db_url == _db_url


async def _clear_if_idle(store: SessionLaunchStore) -> None:
    global _pending
    revision = _revision
    try:
        pending = await store.has_pending()
    except Exception as error:  # noqa: BLE001 - the hint can recover on the next observation
        logger.warning("Could not refresh pending session launches (%s)", type(error).__name__)
        return
    # A launch may commit and flag the hint while the read is in flight.
    if not pending and revision == _revision:
        _pending = False


def _uuid(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        return ""
    try:
        return value if str(UUID(value)) == value else ""
    except ValueError:
        return ""


async def observe(
    repo: StorageRepository, payload: dict, *, harness: HarnessId, observation: dict | None, at: datetime,
) -> SessionLaunch | None:
    """Bind a preselected Claude session or a validated Codex root, once."""
    if not might_be_pending(repo):
        return None
    event = payload.get("hook_event_name")
    if event not in EVENTS or not (session_id := _uuid(payload.get("session_id"))):
        return None

    launch_id, cwd = "", ""
    host: LaunchHost = "claude_code"
    if harness == HarnessId.CODEX:
        host = "codex"
        if observation is None or observation["parent_thread_id"] is not None or observation["source_kind"] == "exec":
            return None
        if not (launch_id := _uuid(payload.get("launch_id"))):
            return None
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or "\x00" in cwd:
            return None
        try:
            cwd = str(await asyncio.to_thread(Path(cwd).resolve))
        except (OSError, ValueError, RuntimeError):
            return None
    elif event != "SessionStart" or payload.get("agent_id"):
        return None

    store = SessionLaunchStore(repo.db_url)
    row = None
    try:
        wait_s = _START_LOCK_WAIT_S if host == "codex" and event == "SessionStart" else None
        row = await store.bind(host=host, session_id=session_id, cwd=cwd, launch_id=launch_id, at=at, wait_s=wait_s)
        if row is not None:
            from aiteam.api.session_launch.files import cleanup_launch

            await cleanup_launch(row.id)
    except Exception as error:  # noqa: BLE001 - reporting an arrival cannot fail the hook
        logger.warning("Could not finish session launch arrival (%s)", type(error).__name__)
    await _clear_if_idle(store)
    return row
