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
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from aiteam.clock import utc_now
from aiteam.services.codex_local_usage import _open_directory

JOURNAL_DIRECTORIES = ("sessions", "archived_sessions")
# File systems keep a directory's modification time in steps, the coarsest of them a second
# or two long: within one, an entry can be added without the time moving on.
_SETTLED_NS = 2_000_000_000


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


def physical_source(path: str | Path | None, codex_home: Path) -> Path | None:
    """A reported path as its file is found below the home's own log directories.

    The session reports it in the spelling of the home it runs with: an alias of this
    home, or another account's home that links to the same logs.
    """
    if not path:
        return None
    source = Path(os.path.abspath(Path(path).expanduser()))
    storages = journal_directories(codex_home)
    for parent in source.parents:
        if parent.name in JOURNAL_DIRECTORIES and (storage := parent.resolve()) in storages:
            return storage / source.relative_to(parent)
    return source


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
    inode: int
    born: float | None


@dataclass
class SourceFolder:
    """One log directory as a sweep last listed it.

    ``changed_ns`` is the directory's own modification time, which moves when an entry is
    added, removed or replaced, not when a file is written. None: it has to be listed again.
    """

    changed_ns: int | None = None
    files: dict[str, SourceFile] = field(default_factory=dict)
    folders: list[Path] = field(default_factory=list)


class SourceSweep:
    """One pass over the log files of a home, resumable so that each step is bounded.

    A whole pass lists every directory. One given ``written_since_ns`` starts from
    ``known``, the home as the pass before left it (``folders``): a directory whose own
    time did not move is not listed again, and of its files only those written since then
    and the ``marked`` ones are looked at. What is written to any other file in place goes
    unseen until a whole pass.

    ``found`` says whether the home has any log directory at all, ``unreadable``
    counts directories that exist but could not be listed: neither is an empty result.
    """

    def __init__(
        self, codex_home: Path, known: Mapping[Path, SourceFolder] | None = None, *,
        written_since_ns: int | None = None, marked: Collection[Path] = (),
    ) -> None:
        self.started_at: datetime = utc_now()
        self.namespace = source_namespace(codex_home)
        self.whole = written_since_ns is None
        self.folders: dict[Path, SourceFolder] = {}
        self.found = False
        self.unreadable = 0
        self.finished = False
        self._known = known or {}
        self._written_since_ns = written_since_ns
        self._marked = marked
        self._entries = self._walk_home(codex_home)

    def advance(self, deadline: float) -> list[SourceFile]:
        """The files looked at until ``deadline`` (``time.monotonic``); sets ``finished`` at the end."""
        files = []
        for entry in self._entries:
            if entry is not None:
                files.append(entry)
            if time.monotonic() >= deadline:
                return files
        self.finished = True
        return files

    def files(self) -> Iterator[SourceFile]:
        """Every file of a home swept to the end, looked at in this pass or not."""
        for folder in self.folders.values():
            yield from folder.files.values()

    def close(self) -> None:
        self._entries.close()

    def _walk_home(self, home: Path) -> Iterator[SourceFile | None]:
        for directory in journal_directories(home):
            self.found = True
            yield from self._walk(directory)

    def _walk(self, directory: Path) -> Iterator[SourceFile | None]:
        known = self._known.get(directory, SourceFolder())
        try:
            changed_ns = os.stat(directory, follow_symlinks=False).st_mtime_ns
        except FileNotFoundError:
            return  # removed since it was listed
        if not self.whole and known.changed_ns == changed_ns:
            folder = self.folders[directory] = known
            yield from self._look_at(directory, folder)
        else:
            folder = self.folders[directory] = SourceFolder()
            yield from self._list(directory, folder, known, changed_ns)
        for child in folder.folders:
            yield from self._walk(child)

    def _look_at(self, directory: Path, folder: SourceFolder) -> Iterator[SourceFile]:
        """The followed files of a directory whose entries are the ones known."""
        marked = {path.name for path in self._marked if path.parent == directory}
        for name, source in folder.files.items():
            if source.mtime_ns < self._written_since_ns and name not in marked:
                continue
            try:
                metadata = os.stat(source.path, follow_symlinks=False)
            except FileNotFoundError:
                continue  # removed since the directory was looked at
            folder.files[name] = source = self._found(source.path, metadata, source)
            yield source

    def _list(
        self, directory: Path, folder: SourceFolder, known: SourceFolder, changed_ns: int,
    ) -> Iterator[SourceFile | None]:
        """List a directory into ``folder``, with a marker per entry: listing itself is bounded."""
        settled = time.time_ns() - changed_ns >= _SETTLED_NS
        try:
            if os.name == "nt":
                descriptor = None
                entries = os.scandir(directory)
            else:
                descriptor = _open_directory(directory)
        except FileNotFoundError:
            return  # removed since it was looked at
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
                            folder.folders.append(child)
                    elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        try:
                            # Windows DirEntry.stat() lacks the file ID used by journal cursors.
                            metadata = os.stat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        before = known.files.get(entry.name)
                        path = directory / entry.name if before is None else before.path
                        folder.files[entry.name] = source = self._found(path, metadata, before)
                        yield source
        finally:
            if descriptor is not None:
                os.close(descriptor)
        folder.changed_ns = changed_ns if settled else None

    def _found(self, path: Path, metadata: os.stat_result, known: SourceFile | None) -> SourceFile:
        """The file at ``path``: ``known`` itself when it is as it was, and its identity when only written to."""
        born = getattr(metadata, "st_birthtime", None)
        if known is None or (known.inode, known.born) != (metadata.st_ino, born):
            identity = source_id(self.namespace, metadata)
        elif (known.size, known.mtime_ns) == (metadata.st_size, metadata.st_mtime_ns):
            return known
        else:
            identity = known.source_id
        return SourceFile(path, identity, metadata.st_size, metadata.st_mtime_ns, metadata.st_ino, born)
