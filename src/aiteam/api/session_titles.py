"""The title a session's own host shows for it, for the lists of sessions.

* Claude Code: the transcript's last ``custom-title`` line (the user's rename) or else
  its last ``ai-title`` line. The host re-appends both as the session goes on, so the
  newest is near the end: only the last ``SCAN_LIMIT`` bytes are read, and of a file
  that grew only what it appended. The transcript is the one the session's agent
  record names, else the main transcript in the project's folder (session_probe).
* Codex: the thread's ``name`` (the host's rename, user or automatic) or else its
  ``title`` (its first prompt), from the state database of the Codex home that
  aiteam.paths resolves, read only (aiteam.api._codex_state.read_path).

A session without either has no title: nothing is made up. A title is its first line
that has text, cut to ``TITLE_MAX_CHARS`` characters. Files are only read, never created; each one
is read again only when its identity, size or modification time changed. Titles are the
user's own words: they go back in local answers and never into a log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from aiteam.api import _codex_state, session_probe
from aiteam.clock import ensure_utc
from aiteam.paths import codex_home, codex_state_db_path
from aiteam.storage.partition import is_own
from aiteam.types import Agent, HarnessId

logger = logging.getLogger(__name__)

TITLE_MAX_CHARS = 200
# The newest title line was within 56 KB of the end in every transcript measured (81 of
# 113 had one); the limit bounds the read of one whose tail has none.
SCAN_LIMIT = 1024 * 1024
_LINE_LIMIT = 64 * 1024  # a title line is a few hundred bytes; longer lines are content
_CACHED_FILES = 2048
_CACHED_THREADS = 4096  # per state database
_CACHED_DATABASES = 8  # Codex homes this process was asked about
# The quoted value finds a title line however its JSON is spaced; inside a message's text the
# quotes are escaped and do not match.
_CUSTOM = b'"custom-title"'
_AI = b'"ai-title"'


@dataclass(frozen=True)
class TitleSource:
    """Where one session's title is read: its host, and for Claude Code its transcript."""

    session_id: str
    harness: str | None
    transcript_path: str = ""  # Claude Code: the transcript an agent record names
    root_path: str = ""  # Claude Code: the project whose folder holds it otherwise
    origin_node: str = ""  # another node's session has its files on that machine: no title here


def title_source(session_id: str, harness: str | None, leaders: Iterable[Agent], *,
                 root_path: str = "", origin_node: str = "") -> TitleSource:
    """A session's source from its leader records: the newest of them that names a transcript."""
    named = [leader for leader in leaders if leader.transcript_path]
    newest = max(named, key=lambda leader: ensure_utc(leader.last_active_at or leader.created_at), default=None)
    return TitleSource(session_id, harness, newest.transcript_path if newest else "", root_path, origin_node)


async def titles(sources: Iterable[TitleSource]) -> dict[str, str]:
    """Session id -> title of each source that has one, read on a worker thread."""
    return await asyncio.to_thread(read_titles, list(sources))


def read_titles(sources: Sequence[TitleSource]) -> dict[str, str]:
    """``titles`` on the calling thread: it reads files."""
    local = [source for source in sources if is_own(source.origin_node)]
    found: dict[str, str] = {}
    codex = [source.session_id for source in local if source.harness == HarnessId.CODEX]
    if codex:
        found.update(_codex_titles(codex))
    for source in local:
        if source.harness == HarnessId.CLAUDE_CODE and (title := _claude_code_title(source)):
            found[source.session_id] = title
    return found


def _first_line(text: str) -> str | None:
    """The first line of ``text`` that has any, its spaces collapsed, cut to ``TITLE_MAX_CHARS``.

    A Codex thread without a name is titled by its whole first prompt: its first line is
    what reads as a name.
    """
    line = next((line for line in text.splitlines() if line.strip()), "")
    return " ".join(line.split())[:TITLE_MAX_CHARS] or None


class _Bounded(OrderedDict):
    """A dict that forgets its least recently used entries past ``limit``. Callers hold ``_lock``."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def get_recent(self, key):
        value = self.get(key)
        if value is not None:
            self.move_to_end(key)
        return value

    def put(self, key, value) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)


_lock = threading.Lock()  # the caches below; reads of files happen outside it


# ── Claude Code ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Scan:
    """What one transcript said when it was last read."""

    stamp: tuple[int, int, int, int]  # device, inode, size, modification time (ns)
    read_to: int  # where its whole lines ended; an appended file is read on from here
    custom: str | None
    ai: str | None


_transcripts = _Bounded(_CACHED_FILES)


def _claude_code_title(source: TitleSource) -> str | None:
    if source.transcript_path:
        path = Path(source.transcript_path)
    elif source.root_path:
        path = session_probe.main_transcript(source.root_path, source.session_id)
    else:
        return None
    key = str(path)
    with _lock:
        known = _transcripts.get_recent(key)
    scan = _rescan(path, known)
    with _lock:
        if scan is None:
            _transcripts.pop(key, None)
        else:
            _transcripts.put(key, scan)
    return (scan.custom or scan.ai) if scan else None


def _stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _open_to_read(path: Path) -> int:
    """A descriptor to read ``path`` with, on any platform.

    Non-blocking where the platform has it, so that a FIFO in its place cannot hold the
    worker (Windows has neither the flag nor such a FIFO); binary where the platform tells
    the two apart, so that the bytes come as written.
    """
    return os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))


def _read_at(fd: int, offset: int, size: int) -> bytes:
    """At most ``size`` bytes from ``offset``, with the calls every platform has (Windows has no pread)."""
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    while size > 0 and (chunk := os.read(fd, size)):
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _rescan(path: Path, known: _Scan | None) -> _Scan | None:
    """The transcript's titles; ``known`` again while the file is unchanged. None: unreadable.

    Any failure to reach the file only loses the title: the lists that show it answer as usual.
    """
    try:
        if known is not None and _stamp(path.stat()) == known.stamp:
            return known
        fd = _open_to_read(path)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            # The host only appends: the same file grown is read on from where it was read to.
            appended = known is not None and known.stamp[:2] == _stamp(info)[:2] and info.st_size > known.stamp[2]
            floor = known.read_to if appended else 0
            start = max(floor, info.st_size - SCAN_LIMIT)
            block = _read_at(fd, start, info.st_size - start)
        finally:
            os.close(fd)
    except (OSError, ValueError):  # ValueError: a recorded path the system cannot name (a NUL in it)
        return None
    custom, ai, whole = _last_titles(block, whole_from_start=start == floor)
    if appended:
        custom, ai = custom or known.custom, ai or known.ai
    # Without a whole line in what was read, the next read starts where this one did.
    return _Scan(_stamp(info), start + whole if whole else floor, custom, ai)


def _last_titles(block: bytes, *, whole_from_start: bool) -> tuple[str | None, str | None, int]:
    """The last custom and AI title among the whole lines of ``block``, and the offset where they end.

    The bytes after the last newline are a line still being written. Unless the block
    starts on a line boundary, its first line is cut and is skipped.
    """
    first = 0 if whole_from_start else block.find(b"\n") + 1
    end = block.rfind(b"\n") + 1
    if end <= first:
        return None, None, end
    return (_last_title(block, first, end, _CUSTOM, "custom-title", "customTitle"),
            _last_title(block, first, end, _AI, "ai-title", "aiTitle"), end)


def _last_title(block: bytes, first: int, end: int, marker: bytes, kind: str, field: str) -> str | None:
    while (found := block.rfind(marker, first, end)) >= 0:
        start = block.rfind(b"\n", first, found) + 1 or first
        stop = block.find(b"\n", found, end)
        if stop - start <= _LINE_LIMIT and (title := _line_title(block[start:stop], kind, field)):
            return title
        end = start
    return None


def _line_title(line: bytes, kind: str, field: str) -> str | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    value = record.get(field) if isinstance(record, dict) and record.get("type") == kind else None
    return _first_line(value) if isinstance(value, str) else None


# ── Codex ────────────────────────────────────────────────────────────────────


@dataclass
class _Threads:
    """Thread titles read from one state database while its files keep ``stamp``."""

    stamp: tuple
    titles: _Bounded  # thread id -> title, None when the thread has none


_databases = _Bounded(_CACHED_DATABASES)


def _database_stamp(path: Path) -> tuple | None:
    """The database's and its WAL's identity, size and modification time; None without a database
    that can be reached (absent, or its folder or disk refuses: then there are no Codex titles).

    A commit changes the WAL, a checkpoint the database.
    """
    stamps = []
    for file in (path, path.with_name(path.name + "-wal")):
        try:
            stamps.append(_stamp(file.stat()))
        except FileNotFoundError:
            stamps.append(None)
        except (OSError, ValueError) as error:
            logger.warning("Codex state file %s could not be read (%s)", file, type(error).__name__)
            return None
    return tuple(stamps) if stamps[0] is not None else None


def _codex_titles(thread_ids: list[str]) -> dict[str, str]:
    path = codex_state_db_path(codex_home())
    stamp = _database_stamp(path)
    if stamp is None:
        return {}
    key = str(path)
    with _lock:
        known = _databases.get_recent(key)
        if known is None or known.stamp != stamp:
            known = _Threads(stamp, _Bounded(_CACHED_THREADS))
            _databases.put(key, known)
        missing = [thread_id for thread_id in dict.fromkeys(thread_ids) if thread_id not in known.titles]
    if missing:
        found = _codex_state.read_path(path, lambda db: _codex_state.thread_names(db, missing))
        # Unreadable now: nothing is remembered, and the next request reads again.
        if found is not None:
            with _lock:
                for thread_id in missing:
                    name, title = found.get(thread_id, ("", ""))
                    known.titles.put(thread_id, _first_line(name) or _first_line(title))
    with _lock:
        return {thread_id: title for thread_id in thread_ids if (title := known.titles.get(thread_id))}
