"""Which session logs a Codex home uses, and which physical file each of them is.

Account homes can share one set of logs: ``sessions`` and ``archived_sessions`` of
such a home are links to the directories of another one, while its login and
configuration are its own. Both the storage a home belongs to and the identity of a
file are therefore taken from the physical side, so every home sharing the logs
names the same storage and the same files (docs/account-usage-monitor-design.md section 2.1).

Directory links below those roots are skipped during scans. POSIX readers also
open each component without following links.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from aiteam.clock import utc_now
from aiteam.services.codex_local_usage import _open_directory

JOURNAL_DIRECTORIES = ("sessions", "archived_sessions")


def source_namespace(codex_home: Path) -> str:
    """Identify the session storage of a home without storing its path in the database.

    Named after the directory that physically holds ``sessions``: the home itself,
    or the home whose logs it links to.
    """
    root = (codex_home.expanduser().absolute() / "sessions").resolve().parent
    return hashlib.sha256(str(root).encode()).hexdigest()


def journal_directories(codex_home: Path) -> list[Path]:
    """Where the logs of a home physically are: its log directories, or those they link to."""
    home = codex_home.expanduser().absolute()
    return [directory for name in JOURNAL_DIRECTORIES if (directory := (home / name).resolve()).is_dir()]


def source_id(namespace: str, metadata: os.stat_result) -> str:
    """The identity of a log file within its storage, the same after a restart of the machine.

    Not the device number: macOS numbers volumes anew at every boot.
    """
    identity = ["inode-v2", namespace, metadata.st_ino, getattr(metadata, "st_birthtime", None)]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def is_junction(path: Path) -> bool:
    """Skip Windows directory junctions but allow cloud-backed directories."""
    if os.name != "nt":
        return False
    if hasattr(os.path, "isjunction"):
        return os.path.isjunction(path)
    try:  # Python 3.11
        return path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return True


def open_source(path: Path) -> BinaryIO:
    """Open a regular log file using the platform's filesystem APIs."""
    if os.name == "nt":
        stream = path.open("rb")
    else:
        parent = _open_directory(path.parent)
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        stream = os.fdopen(descriptor, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise ValueError("unsafe_journal_source")
    return stream


@dataclass(frozen=True)
class SourceFile:
    """One log file as a sweep found it."""

    path: Path
    source_id: str
    size: int
    mtime_ns: int


class SourceSweep:
    """One pass over every log file of a home, resumable so that each step is bounded.

    ``found`` says whether the home has any log directory at all, ``unreadable``
    counts directories that exist but could not be listed: neither is an empty result.
    """

    def __init__(self, codex_home: Path) -> None:
        self.started_at: datetime = utc_now()
        self.namespace = source_namespace(codex_home)
        self.found = False
        self.unreadable = 0
        self.finished = False
        self._entries = self._walk_home(codex_home)

    def advance(self, deadline: float) -> list[SourceFile]:
        """The files found until ``deadline`` (``time.monotonic``); sets ``finished`` at the end."""
        files = []
        for entry in self._entries:
            if entry is not None:
                files.append(entry)
            if time.monotonic() >= deadline:
                return files
        self.finished = True
        return files

    def close(self) -> None:
        self._entries.close()

    def _walk_home(self, home: Path) -> Iterator[SourceFile | None]:
        for directory in journal_directories(home):
            self.found = True
            yield from self._walk(directory)

    def _walk(self, directory: Path) -> Iterator[SourceFile | None]:
        """Yield a marker per entry as well as files, so that listing itself is bounded."""
        try:
            if os.name == "nt":
                descriptor = None
                entries = os.scandir(directory)
            else:
                descriptor = _open_directory(directory)
        except FileNotFoundError:
            return  # removed since it was listed
        except OSError:
            self.unreadable += 1
            return
        try:
            if descriptor is not None:
                entries = os.scandir(descriptor)
            with entries:
                for entry in entries:
                    yield None
                    if entry.is_dir(follow_symlinks=False):
                        child = directory / entry.name
                        if not is_junction(child):
                            yield from self._walk(child)
                    elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        try:
                            # Windows DirEntry.stat() lacks the file ID used by journal cursors.
                            metadata = os.stat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        yield SourceFile(directory / entry.name, source_id(self.namespace, metadata),
                                         metadata.st_size, metadata.st_mtime_ns)
        finally:
            if descriptor is not None:
                os.close(descriptor)
