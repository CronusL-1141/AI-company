"""Fail a test still running after ``hard_timeout`` seconds, with every stack printed first.

pytest's ``faulthandler_timeout`` prints the stacks and lets the test go on hanging: a
full run once waited 12 hours on one worker. Past the limit this plugin writes the
test's id, the stack of every thread and the unfinished tasks of every open event loop
to stderr, then interrupts the main thread, where the tests run, with a signal: the test
fails where it waits, and the run goes on. The process is ended instead when that cannot
work: on Windows, which has no signal to send a thread, at once; elsewhere when the test
is still running another ``hard_timeout`` later, or when a process whose test was failed
has not exited ``hard_timeout`` after its session (the test may have left a thread that
holds the exit). Under xdist the controller then reports the worker crashed while
running the test, once: the test is not run again on the worker that replaces it.

The limit covers the whole test: setup, call and teardown, fixtures included. The ini
option ``hard_timeout`` sets it (``-o hard_timeout=...``; 0 turns it off); it is off under
``--pdb`` and ``--trace``, where a person holds the test. ``tests/conftest.py`` registers
this plugin.
"""

from __future__ import annotations

import asyncio
import faulthandler
import gc
import os
import signal
import threading
import time

import pytest

# The slowest test of a full run took 25s on an idle 46-core machine and 58s on a 12-core
# one under twice its load: the limit leaves a slow CI runner room several times over and
# still ends a hang in minutes.
DEFAULT_SECONDS = 300.0
_SIGNAL = getattr(signal, "SIGALRM", None) if hasattr(signal, "pthread_kill") else None


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini("hard_timeout", "seconds a test may run before it is failed with every stack printed; 0 = off",
                  default=str(DEFAULT_SECONDS))


class _Watchdog:
    """A thread that fails what is armed once it outlives its deadline, and ends the process when it cannot."""

    def __init__(self, seconds: float, stream: int) -> None:
        self._seconds = seconds
        self._stream = stream
        self._changed = threading.Condition()
        self._armed: str | None = None  # what must end by the deadline
        self._can_fail = False  # whether passing the deadline fails it rather than ends the process
        self._since = self._deadline = 0.0
        self._failing: str | None = None  # the test the signal was sent to fail
        self._failed: str | None = None  # the last test failed in this process
        self._signal = _SIGNAL if threading.current_thread() is threading.main_thread() else None
        if self._signal is not None:
            self._previous_handler = signal.signal(self._signal, self._on_signal)
        threading.Thread(target=self._watch, name="hard-timeout", daemon=True).start()

    def arm(self, test: str) -> None:
        self._arm(test, can_fail=self._signal is not None)

    def disarm(self) -> None:
        self._arm(None, can_fail=False)

    def close(self) -> None:
        """At the end of the session: a thread a failed test left can hold the exit, so time that too."""
        if self._signal is not None:
            signal.signal(self._signal, self._previous_handler)
        self._arm(f"the exit of a process whose test {self._failed} was failed" if self._failed else None,
                  can_fail=False)

    def _arm(self, what: str | None, can_fail: bool) -> None:
        with self._changed:
            self._armed, self._can_fail, self._failing = what, can_fail, None
            self._since = time.monotonic()
            self._deadline = self._since + self._seconds
            self._changed.notify()

    def _on_signal(self, _signum: int, _frame: object) -> None:
        # A signal that arrives after its test ended finds nothing to fail: arming cleared it.
        test = self._failing
        if test is not None:
            pytest.fail(f"hard timeout: {test} still running after {self._seconds:g}s; "
                        "every stack at that moment is on stderr")

    def _watch(self) -> None:
        while True:
            with self._changed:
                while self._armed is None or time.monotonic() < self._deadline:
                    self._changed.wait(None if self._armed is None else self._deadline - time.monotonic())
                late, fail, waited = self._armed, self._can_fail, time.monotonic() - self._since
                self._can_fail, self._deadline = False, time.monotonic() + self._seconds
                if fail:
                    self._failing = self._failed = late
            if not fail:
                self._dump(f"{late} still running after {waited:.1f}s; ending process {os.getpid()}")
                os._exit(1)
            self._dump(f"{late} still running after {waited:.1f}s; failing it")
            signal.pthread_kill(threading.main_thread().ident, self._signal)

    def _dump(self, what: str) -> None:
        self._write(f"\n\n+++ hard timeout: {what}; stacks of every thread follow +++\n")
        faulthandler.dump_traceback(file=self._stream, all_threads=True)
        self._write_loop_tasks()
        self._write("+++ hard timeout: end of stacks +++\n")

    def _write_loop_tasks(self) -> None:
        """A thread waiting in an event loop does not show what the loop waits on; its tasks do."""
        try:
            loops = [obj for obj in gc.get_objects()
                     if isinstance(obj, asyncio.AbstractEventLoop) and not obj.is_closed()]
            with open(self._stream, "w", closefd=False, encoding="utf-8", errors="replace") as out:
                for loop in loops:
                    tasks = asyncio.all_tasks(loop)
                    out.write(f"\nEvent loop {loop!r}: {len(tasks)} unfinished tasks\n")
                    for task in tasks:
                        task.print_stack(file=out)
        except Exception as error:  # noqa: BLE001 - the thread stacks are out already; say why the rest is not
            self._write(f"(event loop tasks not printed: {error!r})\n")

    def _write(self, text: str) -> None:
        os.write(self._stream, text.encode("utf-8", "replace"))


_watchdog: _Watchdog | None = None


def pytest_configure(config: pytest.Config) -> None:
    global _watchdog  # noqa: PLW0603
    seconds = float(config.getini("hard_timeout"))
    if seconds <= 0 or config.getoption("usepdb", False) or config.getoption("trace", False):
        return
    # Output capture is suspended while plugins are configured: this is the real stderr,
    # kept for when a test's own output is being captured.
    _watchdog = _Watchdog(seconds, os.dup(2))


def pytest_unconfigure(config: pytest.Config) -> None:
    global _watchdog  # noqa: PLW0603
    if _watchdog is not None:
        _watchdog.close()
        _watchdog = None


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    watchdog = _watchdog
    if watchdog is None:
        return (yield)
    watchdog.arm(item.nodeid)
    try:
        return (yield)
    finally:
        watchdog.disarm()


@pytest.hookimpl(optionalhook=True)
def pytest_handlecrashitem(crashitem: str, report: pytest.TestReport, sched: object) -> None:
    """On the xdist controller: the test a worker crashed in counts as run.

    ``--dist loadfile`` puts a crashed worker's file back in the queue with the test it
    crashed in still pending, so each replacement worker would run (and hang in) it again.
    """
    for work_unit in getattr(sched, "workqueue", {}).values():
        if crashitem in work_unit:
            work_unit[crashitem] = True
