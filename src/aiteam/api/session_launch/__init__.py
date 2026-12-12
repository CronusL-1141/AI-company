"""One explicit entry for new, visible sessions on this machine."""

from __future__ import annotations

from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import SessionLaunch

from . import service


async def launch(
    store: SessionLaunchStore, row: SessionLaunch, *, language: str, focus: bool,
) -> SessionLaunch:
    """Accept one validated request and wait for its recorded result."""
    return await service.submit(store, row, language=language, focus=focus)
