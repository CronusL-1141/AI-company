"""API exits must not wait out a locked database: HTTP shutdown with a hook job stuck on the lock, and SIGTERM.

End to end: a real API process. A SessionEnd hook schedules the leader-usage
capture as a background job (transcript parse, then a DB write). An outside
connection takes the write lock while the job parses, so its write blocks. Then
POST /api/system/shutdown, the path os_restart_api uses. The old drain waited its
3s and then cancelled the job and gathered it; the cancel's cleanup waits for the
lock too (SQLAlchemy closes the connection behind the blocked statement), so the
process stayed up until the lock was released and the restart gave up at 10s.

SIGTERM runs the lifespan exit, which stops the background loops the same way:
a loop caught with its write on the lock could not be stopped until the lock freed.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import signal
import sqlite3
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from sqlalchemy import event

from aiteam.api import deps, exit_writes, request_ledger
from aiteam.api.event_bus import EventBus
from aiteam.api.exit_writes import EXIT_WRITE_BUDGET_SECONDS
from aiteam.api.hook_translator import BACKGROUND_DRAIN_TIMEOUT_SECONDS
from aiteam.api.routes import system
from aiteam.api.state_reaper import StateReaper
from aiteam.loop.watchdog import WatchdogChecker, WatchdogRunner
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from tests.integration.test_hook_ingest_counts_restart import (
    RESTART_EXIT_BUDGET,
    _Api,
    _free_port,
)
from tests.unit.test_reaper_stop_lease_bounded import _holder

# Parsing this takes a fraction of a second: long enough for the test to take the
# lock before the job's write, short enough to end well before the drain budget.
TRANSCRIPT_REQUESTS = 150_000
# The API runs the recorder with its default interval.
RECORDER_TICK_SECONDS = inspect.signature(CodexUsageRecorder).parameters["interval_seconds"].default
# From the cleanup's start: long enough that a cleanup waiting for the lock is told apart
# from one left at the budget.
STUCK_LOOP_LOCK_HOLD = 6.0


def _post(api: _Api, payload: dict, path: str = "/api/hooks/event") -> dict:
    request = urllib.request.Request(
        f"{api.url}{path}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _write_transcript(path: Path) -> None:
    row = {"type": "assistant", "requestId": "", "message": {
        "model": "claude-opus-5", "content": [{"type": "text", "text": "x" * 200}],
        "usage": {"input_tokens": 1, "output_tokens": 2,
                  "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4},
    }}
    with path.open("w", encoding="utf-8") as handle:
        for index in range(TRANSCRIPT_REQUESTS):
            row["requestId"] = f"req_{index}"
            handle.write(json.dumps(row) + "\n")


def test_http_shutdown_leaves_a_locked_background_job_and_exits_in_budget(tmp_path, production_limits):
    api = _Api(tmp_path, _free_port())
    session = str(uuid.uuid4())
    cwd = str(tmp_path / "work")
    Path(cwd).mkdir()
    locker = None
    try:
        # A registered project for the cwd, so SessionStart creates the session's leader.
        _post(api, {"name": "exit-bounds", "root_path": cwd}, path="/api/projects")
        _post(api, {"hook_event_name": "SessionStart", "session_id": session, "cwd": cwd})
        transcript = tmp_path / f"{session}.jsonl"
        _write_transcript(transcript)
        end = _post(api, {
            "hook_event_name": "SessionEnd", "session_id": session, "cwd": cwd,
            "transcript_path": str(transcript), "reason": "exit",
        })
        # The capture was handed to the background, not done in the response.
        assert "deferred" in json.dumps(end), end
        locker = sqlite3.connect(api.env["AITEAM_DB_PATH"], isolation_level=None, timeout=10)
        locker.execute("BEGIN IMMEDIATE")
        request = urllib.request.Request(f"{api.url}/api/system/shutdown", method="POST")
        started_at = time.monotonic()
        with urllib.request.urlopen(request, timeout=5):
            pass
        exited_after = api.exited_after(started_at)
    finally:
        if locker is not None:
            locker.execute("ROLLBACK")
            locker.close()
        api.wait_exit()
    log = api.debug_log()
    print(f"http shutdown with a job stuck on the lock: exited after {exited_after}s")
    # The scenario really had the job in flight at shutdown, blocked on the lock.
    assert "job(s) left unfinished at exit" in log and "leader-usage:" in log, log[-3000:]
    # Response flush, the drain's wait, the exit-write budget, diagnostics; the
    # checkpoint is skipped because the exit writes were left. One second of slack.
    bound = (
        system.RESPONSE_FLUSH_SECONDS + BACKGROUND_DRAIN_TIMEOUT_SECONDS
        + EXIT_WRITE_BUDGET_SECONDS + system.DIAGNOSTICS_FLUSH_SECONDS + 1.0
    )
    assert bound < RESTART_EXIT_BUDGET
    assert exited_after is not None and exited_after < bound, (exited_after, bound)
    assert api.proc.returncode == 0


def test_sigterm_exit_does_not_wait_out_a_locked_database(tmp_path):
    """The lifespan path (SIGTERM) has no outside budget, but it must not hang either.

    SIGTERM is sent once the Codex usage recorder has sent the write for a session log it
    is given while the lock is held, so that write is waiting on the lock.
    Stopping the recorder cancels it, and that cancel used to finish only once the lock
    was free: the exit waited for the outside writer, up to the 30s busy timeout. Every
    background loop stopped on this path can be caught the same way; the recorder is
    the one a test can catch on demand. The request ledger's flush and StateReaper's
    lease release meet the same lock.
    """
    api = _Api(tmp_path, _free_port(), trace_sql=True)
    locker = sqlite3.connect(api.env["AITEAM_DB_PATH"], isolation_level=None, timeout=10)
    try:
        # Marked before the lock is taken, so a write sent while it is being taken is not missed.
        since = api.sql_trace_mark()
        locker.execute("BEGIN IMMEDIATE")
        log = Path(api.env["HOME"]) / ".codex" / "sessions" / "rollout-exit.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"type": "session_meta", "payload": {"id": "exit"}}) + "\n")
        assert api.wait_for_sql(
            "codex-usage-recorder", "BEGIN IMMEDIATE", since=since, timeout=RECORDER_TICK_SECONDS + 30,
        ), "the recorder sent no write while the lock was held"
        started_at = time.monotonic()
        api.proc.send_signal(signal.SIGTERM)
        exited_after = api.exited_after(started_at)
    finally:
        locker.execute("ROLLBACK")
        locker.close()
        api.wait_exit()
    print(f"sigterm with the recorder's write on a held lock: exited after {exited_after}s")
    assert exited_after is not None and exited_after < RESTART_EXIT_BUDGET - 1, (exited_after, api.debug_log()[-3000:])


class _OutsideLock:
    """Another connection's write lock, held from a thread until released."""

    def __init__(self, database: Path) -> None:
        self._database = database
        self._locked, self._release = threading.Event(), threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        try:
            con = sqlite3.connect(self._database, isolation_level=None)
            try:
                con.execute("BEGIN IMMEDIATE")
                self._locked.set()
                self._release.wait(60)  # a cap for a test that never releases it
                con.execute("ROLLBACK")
            finally:
                con.close()
        except BaseException as error:  # noqa: BLE001 - handed to the test
            self._error = error
            self._locked.set()

    async def __aenter__(self) -> _OutsideLock:
        self._thread.start()
        assert await asyncio.to_thread(self._locked.wait, 10), "the outside lock was not taken"
        if self._error is not None:
            raise self._error
        return self

    def release_in(self, seconds: float) -> None:
        asyncio.get_running_loop().call_later(seconds, self._release.set)

    async def __aexit__(self, *_exc: object) -> None:
        self._release.set()
        await asyncio.to_thread(self._thread.join)


class _LeaseWrites:
    """Counts the governance-lease writes sent from here on; under a held lock each then waits on it.

    By statement, not by asyncio task: on Python 3.11 asyncio.wait_for runs the
    watchdog's cycle in an unnamed task of its own.
    """

    def __init__(self, engine) -> None:
        self._engine = engine
        self._count = 0
        self._changed = asyncio.Event()

    def _on_execute(self, _conn, _cursor, statement, *_args) -> None:
        if statement.startswith("INSERT OR IGNORE INTO governance_lease"):
            self._count += 1
            self._changed.set()

    async def sent(self, count: int) -> None:
        async def reached() -> None:
            while self._count < count:
                self._changed.clear()
                await self._changed.wait()

        await asyncio.wait_for(reached(), 10)

    def __enter__(self) -> _LeaseWrites:
        event.listen(self._engine.sync_engine, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self._engine.sync_engine, "before_cursor_execute", self._on_execute)


async def _governance_on_file(tmp_path: Path) -> tuple[StorageRepository, Path]:
    database = tmp_path / "exit.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{database}")
    await repo.init_db()
    return repo, database


async def _run_cleanup(monkeypatch, reaper: StateReaper, watchdog: WatchdogRunner) -> tuple[float, set]:
    """The lifespan cleanup with only the governance loops in it; its duration and the steps it left."""
    for name, value in {"_reaper": reaper, "_watchdog_runner": watchdog, "_hook_translator": None,
                        "_asset_backup": None, "_edge": None}.items():
        monkeypatch.setattr(deps, name, value)
    # The process-wide ledger and engine pool are shared with other tests in this worker.
    monkeypatch.setattr(request_ledger, "flush_request_ledger", _nothing)
    monkeypatch.setattr(deps, "close_db", _nothing)
    already_left = set(exit_writes._abandoned)  # noqa: SLF001
    started = time.monotonic()
    await deps.cleanup_dependencies()
    return time.monotonic() - started, exit_writes._abandoned - already_left  # noqa: SLF001


async def _nothing() -> None:
    """Stands in for the process-wide exit steps these tests leave alone."""


async def _finished(left: set) -> None:
    if left:
        await asyncio.wait(left, timeout=10)


async def test_lifespan_cleanup_does_not_wait_out_governance_loops_stuck_on_the_lock(tmp_path, monkeypatch):
    """The watchdog and the reaper, stopped by the lifespan cleanup, are caught the same way.

    They tick once a minute, too seldom to catch in a real process, so this drives the
    cleanup in process with both started under a held lock: each first cycle takes the
    governance lease, and that write waits on the lock when the cleanup stops them.
    """
    repo, database = await _governance_on_file(tmp_path)
    bus = EventBus(repo=repo)
    reaper, watchdog = StateReaper(repo, bus), WatchdogRunner(WatchdogChecker(repo), bus)
    left: set = set()
    try:
        async with _OutsideLock(database) as lock:
            with _LeaseWrites(get_engine(repo.db_url)) as lease_writes:
                reaper.start()
                watchdog.start()
                await lease_writes.sent(2)  # the reaper's and the watchdog's
                lock.release_in(STUCK_LOOP_LOCK_HOLD)  # an unbounded cleanup returns only then
                elapsed, left = await _run_cleanup(monkeypatch, reaper, watchdog)
        await _finished(left)  # the lock is free: the left stop finishes
    finally:
        await watchdog.stop()  # idempotent; stops the loops if the cleanup never ran
        await reaper.stop()
        await get_engine(repo.db_url).dispose()
    print(f"lifespan cleanup with both governance loops on a held lock: {elapsed:.2f}s")
    # The exit budget and the lease release's own lock wait are equally long, so either may
    # end the stop first. Both are in time; one that never met the lock ends at once.
    assert EXIT_WRITE_BUDGET_SECONDS - 1.0 < elapsed < EXIT_WRITE_BUDGET_SECONDS + 1.0, elapsed


async def test_governance_stop_reaches_the_reaper_while_the_watchdog_is_slow_to_stop(
    tmp_path, monkeypatch, caplog,
):
    """Both loops are told to stop at once; the lease goes back only once both have stopped.

    The reaper is between cycles and the watchdog's cycle takes longer than the exit
    budget to clean up. The reaper must still be stopped within the budget, not left
    behind the watchdog; and the lease, which either loop would renew, goes back only
    after the watchdog has stopped too.
    """
    caplog.set_level(logging.INFO, logger="aiteam")
    repo, database = await _governance_on_file(tmp_path)
    bus = EventBus(repo=repo)
    reaper, watchdog = StateReaper(repo, bus), WatchdogRunner(WatchdogChecker(repo), bus)
    holder = reaper._lease_holder  # noqa: SLF001
    assert await repo.try_acquire_governance_lease(holder, ttl_seconds=180)
    reaper_idle, watchdog_busy, watchdog_cleaned_up = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def idle_cycle() -> None:  # the reaper between cycles; what a cycle does is not this test's
        reaper_idle.set()

    async def slow_to_stop_cycle() -> None:
        watchdog_busy.set()
        try:
            await asyncio.Event().wait()
        finally:
            await watchdog_cleaned_up.wait()

    monkeypatch.setattr(reaper, "_reap_cycle", idle_cycle)
    monkeypatch.setattr(watchdog, "_run_cycle", slow_to_stop_cycle)
    reaper.start()
    watchdog.start()
    await asyncio.wait_for(asyncio.gather(reaper_idle.wait(), watchdog_busy.wait()), 10)
    left: set = set()
    try:
        async with _OutsideLock(database) as lock:
            # Past the budget, and past the release's own lock wait: a release that did
            # not wait for the watchdog would have given up by then.
            held = EXIT_WRITE_BUDGET_SECONDS + 2.0
            lock.release_in(held)
            asyncio.get_running_loop().call_later(held, watchdog_cleaned_up.set)
            elapsed, left = await _run_cleanup(monkeypatch, reaper, watchdog)
            stopped_in_budget = [r.getMessage() for r in caplog.records]
            await _finished(left)  # once the watchdog has cleaned up, as timed above
        # Read before the cleanup below, whose own stops would hand the lease back anyway.
        lease = await asyncio.to_thread(_holder, database)
        messages = [r.getMessage() for r in caplog.records]
    finally:
        await watchdog.stop()  # idempotent; stops the loops if the cleanup never ran
        await reaper.stop()
        await get_engine(repo.db_url).dispose()
    print(f"governance stop with a watchdog slow to stop: {elapsed:.2f}s")
    assert elapsed < EXIT_WRITE_BUDGET_SECONDS + 1.0, elapsed
    assert "StateReaper stopped" in stopped_in_budget, stopped_in_budget
    assert lease == "", messages
    released = messages.index(f"Governance lease released by {holder}")
    assert messages.index("WatchdogRunner已停止") < released, messages
