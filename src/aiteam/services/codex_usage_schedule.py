"""What the usage recorder reads next, and how far the session logs have been read.

Only files with bytes not read yet are due. A home keeps thousands of finished
sessions, so a turn for each of them would leave the one session in use waiting for
all the others; here a file that did not change costs one ``stat`` per sweep. Of the
due files the most recently written comes first: a session in use is caught up
before the history behind it (docs/account-usage-monitor-design.md section 2.2).

The same bookkeeping answers whether usage since a moment is complete. That
is a statement about files, never about how much usage was found.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiteam.clock import from_timestamp
from aiteam.services.codex_usage_sources import SourceFile, SourceSweep
from aiteam.storage.codex_usage_journal import SourceReadState
from aiteam.types import CodexUsageCoverage, CodexUsageSourceCursor


@dataclass(frozen=True)
class _Swept:
    """What the last finished sweep found out about the home as a whole."""

    started_at: datetime | None = None
    found: bool | None = None
    unreadable: int = 0


@dataclass(frozen=True)
class _Standing:
    """What the last closed tick left; readers see only this, never a tick half done."""

    swept: _Swept = _Swept()
    due: tuple[tuple[datetime, int], ...] = ()  # (last write, unread bytes) of each file still due


class SourceSchedule:
    """The files of one storage that still have unread bytes. Not thread-safe: one tick at a time."""

    def __init__(self, namespace: str, read: Mapping[str, SourceReadState]) -> None:
        self.namespace = namespace
        self._read = dict(read)
        self._due: dict[str, SourceFile] = {}
        self._sweep: SourceSweep | None = None
        self._seen: set[str] = set()
        self._swept = _Swept()
        self._standing = _Standing()

    def sweep(self, codex_home: Path, deadline: float) -> bool:
        """Look for changed files until ``deadline``; True when a whole sweep finished now."""
        if self._sweep is None:
            self._sweep, self._seen = SourceSweep(codex_home), set()
        sweep = self._sweep
        for source in sweep.advance(deadline):
            self._seen.add(source.source_id)
            if self._changed(source):
                self._due[source.source_id] = source
        if not sweep.finished:
            return False
        # A file that is gone has nothing left to read; what was read of it is recorded.
        self._due = {key: source for key, source in self._due.items() if key in self._seen}
        self._read = {key: state for key, state in self._read.items() if key in self._seen}
        self._swept = _Swept(sweep.started_at, sweep.found, sweep.unreadable)
        self._sweep = None
        return True

    def _changed(self, source: SourceFile) -> bool:
        state = self._read.get(source.source_id)
        return state is None or not state.finished or (state.size, state.mtime_ns) != (source.size, source.mtime_ns)

    def next_due(self, skip: set[str]) -> SourceFile | None:
        """The most recently written file with unread bytes, leaving out ``skip``."""
        return max((source for key, source in self._due.items() if key not in skip),
                   key=lambda source: source.mtime_ns, default=None)

    def record(self, cursor: CodexUsageSourceCursor) -> None:
        """Take in a committed scan."""
        state = SourceReadState(cursor.source_size, cursor.source_mtime_ns,
                                cursor.offset + cursor.pending_bytes, cursor.status != "scan_limited")
        self._read[cursor.source_id] = state
        if state.finished:
            self._due.pop(cursor.source_id, None)

    def settle(self) -> None:
        """Close a tick: what is still due now is what ``coverage`` reports until the next one."""
        self._standing = _Standing(
            self._swept,
            tuple((from_timestamp(source.mtime_ns / 1e9), self._unread(source)) for source in self._due.values()),
        )

    def _unread(self, source: SourceFile) -> int:
        state = self._read.get(source.source_id)
        return max(0, source.size - (state.offset if state is not None else 0))

    def coverage(self, since: datetime) -> CodexUsageCoverage:
        """How completely usage after ``since`` is recorded, as the last tick left it.

        A file last written before ``since`` cannot hold such usage, so history still
        being read does not count against it.
        """
        swept = self._standing.swept
        unread = [size for written_at, size in self._standing.due if written_at >= since]
        return CodexUsageCoverage(
            complete_through=swept.started_at if swept.found and not swept.unreadable and not unread else None,
            sources_found=swept.found, pending_files=len(unread), pending_bytes=sum(unread),
        )

    def close(self) -> None:
        if self._sweep is not None:
            self._sweep.close()
            self._sweep = None
