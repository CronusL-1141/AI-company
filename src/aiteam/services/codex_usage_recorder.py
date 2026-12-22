"""API-lifetime local usage recording, independent of account prediction.

Each tick looks for session logs that changed and reads them, most recently written
first, until its time is up (codex_usage_schedule). It looks where a session may be
writing, ``mark`` naming one more; every so many ticks, on the first one and for
``coverage`` it looks at every log. ``coverage`` says how far that has got, so that a
reader of the recorded usage can tell "none" from "not read yet"; ``active_since`` says
whether anything was written, for the account monitor.

Each tick then prices the responses it entered (codex_usage_pricer), and advances the
time-bucketed usage ledger over new facts (aiteam.storage.usage_buckets) when the
recorder is given the ledger: no timer of their own, and what fails is retried on the
next tick without holding up recording.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

from aiteam import paths
from aiteam.services.codex_usage_journal import scan_journal_file
from aiteam.services.codex_usage_pricer import CodexUsagePricer
from aiteam.services.codex_usage_schedule import WHOLE_SWEEP_EVERY, SourceSchedule
from aiteam.services.codex_usage_sources import SourceFile, source_namespace
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.usage_buckets import UsageBucketStore
from aiteam.types import CodexUsageCoverage

_logger = logging.getLogger(__name__)

# One committed slice of a file: reading gives way to the database between slices.
_SLICE_BYTES = 2 * 1024 * 1024 + 32768
# The most an estimate or the account monitor waits for a tick.
COVERAGE_WAIT_SECONDS = 10.0


class CodexUsageRecorder:
    """Incrementally save local facts without native requests or account lookup."""

    def __init__(
        self, repository: CodexUsageJournalRepository, *, codex_home: Path | None = None,
        interval_seconds: float = 5, max_scan_seconds: float = 1,
        buckets: UsageBucketStore | None = None,
    ) -> None:
        self._repository = repository
        self._buckets = buckets
        self._projection_started = False
        self._projection_due = True  # facts may be recorded that the ledger does not hold yet
        self._home = codex_home if codex_home is not None else paths.codex_home()
        self._pricer = CodexUsagePricer(repository.db_url, self._home)
        self._schedule: SourceSchedule | None = None
        self._interval = max(0.01, interval_seconds)
        self._max_seconds = max(0.01, max_scan_seconds)
        self._marked: set[str] = set()
        self._ticks_per_whole_sweep = max(1, round(WHOLE_SWEEP_EVERY.total_seconds() / self._interval))
        self._ticks_to_whole_sweep = 0
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lifecycle_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self.last_result: dict[str, int | str] = {}
        self.last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done() and not self._stop.is_set()

    @staticmethod
    async def _thread(function, *args, **kwargs):
        """Do not leave a file-reading worker running after cancellation."""
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.is_running:
                return
            await self._repository.init_db()
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="codex-usage-recorder")

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stop.set()
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
                self._task = None
            async with self._tick_lock:
                if self._schedule is not None:
                    await self._thread(self._schedule.close)

    async def coverage(self, *, since: datetime, through: datetime) -> CodexUsageCoverage:
        """How completely usage after ``since`` is recorded, after reading up to ``through`` if need be.

        A sample taken just now is later than the last tick: one tick more usually
        covers it. What that tick cannot finish is reported as still pending.
        """
        coverage = self._coverage(since)
        if coverage.complete_through is None or coverage.complete_through < through:
            try:
                async with asyncio.timeout(COVERAGE_WAIT_SECONDS):
                    await self.run_once(whole=True)
            except Exception as error:  # noqa: BLE001 - reported as not covered, never raised to a reader
                _logger.warning("Codex usage could not be brought up to date (%s)", type(error).__name__)
            coverage = self._coverage(since)
        return coverage

    def _coverage(self, since: datetime) -> CodexUsageCoverage:
        return CodexUsageCoverage() if self._schedule is None else self._schedule.coverage(since)

    def mark(self, path: str) -> None:
        """Have the next tick look at this session log, however long ago it was written: its session is at work."""
        self._marked.add(path)

    async def active_since(self, since: datetime) -> bool | None:
        """Whether a session log was written after ``since``, as the last tick found them; None when unknown.

        A tick under way is waited for: right after a start it is the first to look.
        """
        if not self.is_running:
            return None
        async with asyncio.timeout(COVERAGE_WAIT_SECONDS), self._tick_lock:
            return None if self._schedule is None else await self._thread(self._schedule.written_since, since)

    async def run_once(self, *, whole: bool = False) -> dict[str, int | str]:
        """Read what changed for a bounded time; database arbitration protects other workers.

        ``whole``: look at every log for changes, which is otherwise done once in
        ``WHOLE_SWEEP_EVERY``.
        """
        async with self._tick_lock:
            if self._buckets is not None and not self._projection_started:
                # Before this tick records anything: what is recorded from here on is
                # projected as it comes, what was recorded before is the backfill's.
                self._projection_started = await self._start_projection()
            result: dict[str, int | str] = {
                "files_checked": 0, "bytes_read": 0, "committed_batches": 0,
                "observations_seen": 0, "cursor_conflicts": 0, "source_errors": 0,
                "status": "scan_complete",
            }
            await self._read_changes(time.monotonic(), result, whole=whole)
            await self._price(result)
            if self._projection_started:
                await self._project_buckets(result)
            self.last_result = result
            return result

    async def _current_schedule(self) -> SourceSchedule:
        """The schedule of the storage the home uses now (an account home may get its links later)."""
        namespace = await self._thread(source_namespace, self._home)
        if self._schedule is None or self._schedule.namespace != namespace:
            if self._schedule is not None:
                await self._thread(self._schedule.close)
            self._schedule = SourceSchedule(namespace, await self._repository.read_states(namespace))
            self._ticks_to_whole_sweep = 0
        return self._schedule

    async def _read_changes(self, started: float, result: dict, *, whole: bool) -> None:
        deadline = started + self._max_seconds
        schedule = await self._current_schedule()
        self._ticks_to_whole_sweep -= 1
        whole = whole or self._ticks_to_whole_sweep <= 0
        marked, self._marked = self._marked, set()
        try:
            # Half the time at most, so that a home too large for one sweep is still being read.
            if not await self._thread(schedule.sweep, self._home, started + self._max_seconds / 2,
                                      whole=whole, marked=marked):
                result["status"] = "scan_limited"
            elif whole:
                self._ticks_to_whole_sweep = self._ticks_per_whole_sweep
                self._projection_due = True  # another recorder of this database may have recorded facts
        except OSError:
            result["source_errors"] += 1
            await self._thread(schedule.close)
        failed: set[str] = set()
        seen: set[str] = set()
        while (source := schedule.next_due(failed)) is not None:
            if time.monotonic() >= deadline:
                result["status"] = "scan_limited"
                break
            try:
                committed = await self._read_slice(schedule, source, deadline, result)
            except (OSError, ValueError, RecursionError):
                result["source_errors"] += 1
                committed = False
            if not committed:
                failed.add(source.source_id)  # still due: the next tick tries again
            seen.add(source.source_id)
        result["files_checked"] = len(seen)
        schedule.settle()

    async def _read_slice(
        self, schedule: SourceSchedule, source: SourceFile, deadline: float, result: dict,
    ) -> bool:
        """Record the next part of one file; False when another recorder got there first."""
        previous = await self._repository.get_cursor(source.source_id)
        batch = await self._thread(
            scan_journal_file, source.path, schedule.namespace, previous, max_bytes=_SLICE_BYTES, deadline=deadline,
        )
        result["bytes_read"] += batch.bytes_read
        if not await self._repository.commit_batch(batch):
            result["cursor_conflicts"] += 1
            return False
        result["committed_batches"] += 1
        result["observations_seen"] += len(batch.observations)
        self._projection_due = True
        schedule.record(batch.cursor)
        return True

    async def _price(self, result: dict[str, int | str]) -> None:
        """Price what is entered, in as much time as reading gets; the rest waits for the next tick."""
        try:
            result["responses_priced"] = await self._pricer.run(deadline=time.monotonic() + self._max_seconds)
        except Exception as error:  # noqa: BLE001 - recording must not depend on prices
            result["pricing_error"] = type(error).__name__
            _logger.warning("Codex usage pricing failed (%s)", type(error).__name__)

    async def _start_projection(self) -> bool:
        try:
            await self._buckets.start_codex_projection()  # type: ignore[union-attr]
        except Exception as error:  # noqa: BLE001 - recording must not depend on the ledger
            _logger.warning("Codex usage bucket projection not started (%s)", type(error).__name__)
            return False
        return True

    async def _project_buckets(self, result: dict[str, int | str]) -> None:
        """Advance the usage ledger over new facts, if any; a failure waits for the next tick."""
        if not self._projection_due:
            result["bucket_facts_projected"] = result["bucket_windows_projected"] = 0
            return
        try:
            projection = await self._buckets.project_codex()  # type: ignore[union-attr]
        except Exception as error:  # noqa: BLE001 - recording must not depend on the ledger
            result["bucket_projection_error"] = type(error).__name__
            _logger.warning("Codex usage bucket projection failed (%s)", type(error).__name__)
            return
        # One pass is bounded: after one that found facts there may be more.
        self._projection_due = projection is None or projection.facts > 0
        if projection is not None:
            result["bucket_facts_projected"] = projection.facts
            result["bucket_windows_projected"] = projection.windows

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.last_error = type(error).__name__
                _logger.warning("Codex usage recorder failed (%s)", self.last_error)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass
