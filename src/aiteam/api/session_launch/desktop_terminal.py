"""Windows and Linux use one installed console command for one already-recorded session."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

from aiteam import paths
from aiteam.database_path import default_db_path
from aiteam.desktop import install, layout, program_state
from aiteam.runtime.registry import same_database
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchOutcome, SessionLaunch

from . import system_terminal
from .files import valid_launch_id

_OPEN_SECONDS = 20


def program() -> Path | None:
    """A system terminal must be able to find the same data and the same install without the API environment."""
    if sys.platform not in ("linux", "win32"):
        return None
    root = layout.user_root()
    try:
        if not root.is_dir() or (root / program_state.RETIRED).exists():
            return None
        selected = install.bound_environment(root)
        if not (same_database(Path(selected["AITEAM_DB_PATH"]), default_db_path().resolve())
                and Path(selected[paths.DATA_DIR_ENV]) == paths.os_data_dir().resolve()):
            return None
        layout.selected_version(root)
        for command in ("aiteam-app", "aiteam-host"):
            executable = layout.executable(root, command)
            if not executable.is_file() or not os.access(executable, os.X_OK):
                return None
    except (layout.PackageError, ValueError, OSError):
        return None
    return root


def _manual(root: Path, launch_id: str) -> LaunchOutcome:
    entry = layout.executable(root, "aiteam-app")
    command = str(entry)
    if any(char in command for char in "\n\r\x00"):
        return LaunchOutcome(status="failed", reason="invalid_command")
    for name in ("aiteam", "aiteam-app"):
        resolved = shutil.which(name)
        if resolved and Path(resolved).resolve() == layout.executable(root, name).resolve():
            command = name
            break
    windows = sys.platform == "win32"
    if command == str(entry):
        command = "& '" + command.replace("'", "''") + "'" if windows else shlex.quote(command)
    return LaunchOutcome(status="manual", actual_where="manual", detail={
        "command": f"{command} launch --manual {launch_id}", "terminal_entry": True,
        "powershell": windows, "fallback_reason": "terminal_unavailable",
    })


def _unknown(reason: str) -> LaunchOutcome:
    return LaunchOutcome(status="unknown", actual_where="terminal", reason=reason, detail={"terminal_entry": True})


async def _await_terminal(store: SessionLaunchStore, launch_id: str) -> LaunchOutcome:
    """Read only this request's short handoff. The surrounding timeout includes terminal creation."""
    for _ in range(200):
        current = await store.get(launch_id)
        if not current or current.status == "unknown":
            return _unknown("interrupted")
        if current.status == "failed":
            return LaunchOutcome(status="failed", actual_where="terminal", reason=current.reason)
        if current.status in ("opened", "arrived"):
            return LaunchOutcome(status="opened", actual_where="terminal")
        await asyncio.sleep(0.1)
    return _unknown("open_timeout")


async def open_window(row: SessionLaunch, store: SessionLaunchStore, root: Path, *, focus: bool) -> LaunchOutcome:
    if not valid_launch_id(row.id):
        return LaunchOutcome(status="failed", reason="files_unavailable")
    if row.where == "orca":
        return LaunchOutcome(status="failed", reason="platform_unsupported")
    entry = layout.executable(root, "aiteam-host")
    deadline = time.monotonic() + _OPEN_SECONDS
    try:
        async with asyncio.timeout(_OPEN_SECONDS):
            if not await store.note_terminal_attempt(row.id):
                return _unknown("interrupted")
            result = await system_terminal.dispatch(entry, row.id, focus=focus, deadline=deadline)
            if result == "unavailable":
                return await asyncio.to_thread(_manual, root, row.id)
            if result != "sent":
                return _unknown("open_failed")
            return await _await_terminal(store, row.id)
    except TimeoutError:
        return _unknown("open_timeout")
    except OSError:
        return _unknown("open_failed")


async def availability() -> dict[str, str | None] | None:
    if not await asyncio.to_thread(program):
        return None
    terminal = None if await system_terminal.available() else "terminal_unavailable"
    return {"orca": "platform_unsupported", "terminal": terminal, "manual": None}
