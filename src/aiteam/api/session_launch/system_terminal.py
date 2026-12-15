"""Dispatch an explicit session launch to a system terminal."""

from __future__ import annotations

import asyncio
import math
import sys
import time
from pathlib import Path
from uuid import UUID

from . import system_terminal_linux, system_terminal_windows

_AVAILABILITY_TIMEOUT = 10


def _adapter():
    if sys.platform == "win32":
        return system_terminal_windows
    if sys.platform == "linux":
        return system_terminal_linux
    return None


async def _prepare(deadline: float) -> system_terminal_linux.Terminal | system_terminal_windows.Terminal | None:
    adapter = _adapter()
    remaining = deadline - time.monotonic()
    if adapter is None or remaining <= 0:
        return None
    try:
        async with asyncio.timeout(remaining):
            return await asyncio.to_thread(adapter.prepare, deadline)
    except TimeoutError:
        return None


async def available() -> bool:
    """Check the current desktop and launcher without creating any windows."""
    return await _prepare(time.monotonic() + _AVAILABILITY_TIMEOUT) is not None


async def dispatch(entry: Path, launch_id: str, *, focus: bool, deadline: float) -> str:
    """Send one creation request before the monotonic deadline."""
    if not entry.is_absolute() or "\0" in str(entry) or not math.isfinite(deadline):
        return "unavailable"
    try:
        if str(UUID(launch_id)) != launch_id:
            return "unavailable"
    except ValueError:
        return "unavailable"

    plan = await _prepare(deadline)
    remaining = deadline - time.monotonic()
    if plan is None or remaining <= 0:
        return "unavailable"

    # The selected terminal owns focus. The API sends no focus command.
    try:
        async with asyncio.timeout(remaining):
            return await asyncio.to_thread(plan.start, (str(entry), "open-session", launch_id), deadline)
    except TimeoutError:
        return "unknown"
