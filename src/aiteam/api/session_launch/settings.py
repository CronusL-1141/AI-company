"""Process availability and the local opt-out for agent-initiated launches."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping

from aiteam.api import settings_file

AGENT_ENABLED_DEFAULT = True
KEY = "session_launch_agent_enabled"

_enabled = AGENT_ENABLED_DEFAULT
_unavailable: str | None = "not_started"
_store_lock = asyncio.Lock()


def start(config: Mapping, process_reason: str | None) -> None:
    """Use the process check performed at startup, independent of host transports."""
    global _enabled, _unavailable
    if sys.platform == "win32" and process_reason == "platform_unsupported":
        from . import desktop_terminal

        if desktop_terminal.program():
            process_reason = None
    value = config.get(KEY)
    _enabled = value if isinstance(value, bool) else AGENT_ENABLED_DEFAULT
    _unavailable = process_reason


def agent_enabled() -> bool:
    return _enabled


def unavailable_reason() -> str | None:
    return _unavailable


async def store(enabled: bool) -> None:
    """Serialize file and cache changes in the same order, even for concurrent PUTs."""
    global _enabled
    async with _store_lock:
        await asyncio.to_thread(settings_file.update_config, {KEY: enabled})
        _enabled = enabled
