"""Short-lived launch files under the OS data directory. No background cleaner."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from uuid import UUID

from aiteam.paths import os_data_dir
from aiteam.services import managed_paths
from aiteam.types import SessionLaunch

from .sources import source_line

logger = logging.getLogger(__name__)
MAX_AGE_SECONDS = 86400


def launch_root() -> Path:
    return os_data_dir() / "launches"


def first_message(row: SessionLaunch, language: str) -> str:
    line = source_line(source=row.source, source_name=row.source_name, launch_id=row.id,
                       task_id=row.task_id, language=language)
    return line + "\n" + row.prompt


def _write(path: Path, content: str, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content.encode("utf-8"))


def write_script(folder: Path, content: str) -> Path:
    """Called in a worker thread by the terminal and manual backends."""
    script = folder / "terminal.command"
    _write(script, content, 0o700)
    return script


def write_orca_script(folder: Path, content: str) -> None:
    _write(folder / "orca.command", content, 0o600)


def valid_launch_id(value: str) -> bool:
    if len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _unlinked(path: Path) -> bool:
    """Respect links at every level below the selected OS data directory."""
    try:
        managed_paths.check(os_data_dir(), path)
    except managed_paths.LinkedPathError:
        return False
    return True


def _remove(launch_id: str) -> None:
    folder = launch_root() / launch_id
    if not valid_launch_id(launch_id) or not _unlinked(folder):
        return
    try:
        (folder / "prompt.txt").unlink(missing_ok=True)
        (folder / "terminal.command").unlink(missing_ok=True)
        (folder / "orca.command").unlink(missing_ok=True)
        folder.rmdir()
    except FileNotFoundError:
        pass  # The terminal also removes its own files.
    except OSError:
        logger.warning("Could not remove launch files for %s", launch_id, exc_info=True)


def _expire() -> None:
    if not _unlinked(launch_root()) or not launch_root().is_dir():
        return
    cutoff = time.time() - MAX_AGE_SECONDS
    for folder in launch_root().iterdir():
        try:
            if _unlinked(folder) and folder.is_dir() and folder.stat().st_mtime < cutoff:
                _remove(folder.name)
        except FileNotFoundError:
            continue


def _prepare(row: SessionLaunch, language: str) -> Path:
    if not valid_launch_id(row.id) or not _unlinked(launch_root()):
        raise ValueError("Invalid launch folder")
    launch_root().mkdir(mode=0o700, exist_ok=True)
    _expire()
    folder = launch_root() / row.id
    folder.mkdir(mode=0o700)
    try:
        _write(folder / "prompt.txt", first_message(row, language), 0o600)
    except OSError:
        _remove(row.id)
        raise
    return folder


def _read_prompt(row: SessionLaunch) -> str:
    if not valid_launch_id(row.id):
        raise ValueError("Invalid launch id")
    folder = launch_root() / row.id
    path = folder / "prompt.txt"
    if not _unlinked(path) or not path.is_file():
        raise FileNotFoundError(path)
    if folder.stat().st_mtime < time.time() - MAX_AGE_SECONDS:
        raise FileNotFoundError(path)
    # Decoding bytes avoids the newline conversion of a text stream on Windows.
    prompt = path.read_bytes().decode("utf-8")
    header, separator, body = prompt.partition("\n")
    if not header or not separator or body != row.prompt:
        raise ValueError("Launch file does not match the request")
    return prompt


async def read_launch_prompt(row: SessionLaunch) -> str:
    """Read the original first message, including its source line and final newlines."""
    return await asyncio.to_thread(_read_prompt, row)


async def prepare_files(row: SessionLaunch, language: str) -> Path:
    return await asyncio.to_thread(_prepare, row, language)


async def cleanup_launch(launch_id: str) -> None:
    await asyncio.to_thread(_remove, launch_id)


async def cleanup_expired() -> None:
    try:
        await asyncio.to_thread(_expire)
    except OSError:
        logger.warning("Could not check expired launch files", exc_info=True)
