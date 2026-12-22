"""What the usage recorder reads next, and how far the session logs have been read.

Only files with bytes not read yet are due. A home keeps thousands of finished
sessions, so a turn for each of them would leave the one session in use waiting for
all the others. Which files changed is asked of those a session may still be writing
to: a new one shows in its directory, one written to within ``FOLLOWED_FOR`` is looked
at every time, one a hook names is looked at once more. Every ``WHOLE_SWEEP_EVERY``
all files are, for what none of these tells. Of the due files the most recently written
comes first: a session in use is caught up before the history behind it
(docs/account-usage-monitor-design.md section 2.2).

The same bookkeeping answers whether usage since a moment is complete. That
is a statement about files, never about how much usage was found.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from aiteam.clock import from_timestamp, utc_now
from aiteam.services.codex_usage_sources import SourceFile, SourceSweep, physical_source
from aiteam.storage.codex_usage_journal import SourceReadState
from aiteam.types import CodexUsageCoverage, CodexUsageSourceCursor

# A session is resumed in place, in the file it has. Of about 5,100 sessions that send no
# hooks (``codex exec``, mostly) the longest pause was 78.8 hours (measured 2026-12-21).
FOLLOWED_FOR = timedelta(days=7)
# How late what was written to a file followed no more, by a session that sends no hooks,
# is recorded at most. The recorder counts its ticks up to it.
WHOLE_SWEEP_EVERY = timedelta(seconds=60)


@dataclass(frozen=True)
class _Swept:
    """What the last whole sweep found out about the home."""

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
        self._marked: set[str] = set()
        self._due: dict[str, SourceFile] = {}
        self._sweep: SourceSweep | None = None  # under way
        self._last: SourceSweep | None = None  # finished, whole or not: the files as they are known
        self._swept = _Swept()
        self._standing = _Standing()

    def sweep(self, codex_home: Path, deadline: float, *, whole: bool, marked: Iterable[str] = ()) -> bool:
        """Look for changed files until ``deadline``; True when a sweep finished now.

        ``whole``: at every file, which a sweep already under way that does not is given
        up for. ``marked``: files to look at this once, as a hook spells their paths.
        """
        self._marked.update(marked)
        if self._sweep is not None and whole and not self._sweep.whole:
            self.close()
        if self._sweep is None:
            self._sweep = self._start_sweep(codex_home, whole)
        sweep = self._sweep
        for source in sweep.advance(deadline):
            if self._changed(source):
                self._due[source.source_id] = source
        if not sweep.finished:
            return False
        self._finish(sweep)
        return True

    def _start_sweep(self, codex_home: Path, whole: bool) -> SourceSweep:
        known = self._last.folders if self._last is not None else None
        if whole:
            return SourceSweep(codex_home, known)
        marked = {physical_source(path, codex_home) for path in self._marked}
        self._marked.clear()
        return SourceSweep(codex_home, known, marked=marked,
                           written_since_ns=time.time_ns() - int(FOLLOWED_FOR.total_seconds() * 1e9))

    def _finish(self, sweep: SourceSweep) -> None:
        # A file that is gone has nothing left to read; what was read of it is recorded.
        if sweep.whole or self._due:
            present = {source.source_id for source in sweep.files()}
            self._due = {key: source for key, source in self._due.items() if key in present}
            if sweep.whole:
                self._read = {key: state for key, state in self._read.items() if key in present}
                self._swept = _Swept(sweep.started_at, sweep.found, sweep.unreadable)
        self._last, self._sweep = sweep, None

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

    def written_since(self, since: datetime) -> bool | None:
        """Whether any file was written after ``since``, as the last sweep found them. Not during a tick.

        None where one could have been missed: no log directory, one that cannot be
        listed, or a sweep longer ago than ``WHOLE_SWEEP_EVERY``.
        """
        last = self._last
        if last is None:
            return None
        if from_timestamp(max((source.mtime_ns for source in last.files()), default=0) / 1e9) > since:
            return True
        if not last.found or last.unreadable or utc_now() - last.started_at > WHOLE_SWEEP_EVERY:
            return None
        return False

    def close(self) -> None:
        if self._sweep is not None:
            self._sweep.close()
            self._sweep = None
