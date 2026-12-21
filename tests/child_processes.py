"""Every process a test starts: what it carries, and the sweep of those still running.

A test starts its processes with the environment it chooses (its own, or an explicit ``env``).
On top of that, ``subprocess.Popen`` (asyncio's subprocesses go through it too) gives each one,
unless the test set them itself:

* ``RUN_ENV``: the test run that started it, inherited by everything it starts in turn. When
  the run ends, the process that owns it (the xdist controller, or the one process of a run
  without xdist) ends every process still marked with it, a process group at a time where a
  marked process leads one. A worker killed in the middle of a test, or a test that never
  stopped what it started, no longer leaves a service running for days (task 3ac5dd02: ten
  test APIs, 1.83 GB, up to five days). At its start a run also ends what runs whose owner is
  gone left behind: a run killed outright never gets to its own sweep.
* ``aiteam.paths.DEFAULT_PORT_ENV``: a client of the OS service told no address (no
  AITEAM_API_URL, no port file) tries ``UNREACHABLE_PORT``, where nothing can listen without
  root, instead of 8000, where the developer's live service listens. The test process itself
  keeps 8000; tests/conftest.py refuses its connections there.

``rewrite`` turns the command a test runs into the one that is started (testlib.unhurried sets
it for the test it lifts the limits of). tests/conftest.py registers this plugin.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Callable, Mapping

import psutil
import pytest

from aiteam.paths import DEFAULT_PORT_ENV

RUN_ENV = "AITEAM_TEST_RUN"
# The discard port: binding it takes root, so a connection there is refused.
UNREACHABLE_PORT = 9
# How long a swept process has to exit on SIGTERM before it gets SIGKILL.
GRACE_S = 5.0
# A run's mark is its owner's pid and start time; a pid reused by a later process starts later.
_START_TOLERANCE_S = 1.0

_ORIGINAL_POPEN = subprocess.Popen
_CWD_POSITION, _ENV_POSITION = 8, 9  # their places among Popen's arguments after args


def _as_given(args, cwd):
    return args


rewrite: Callable[[object, object], object] = _as_given
# This process's run, kept here too: a test may clear os.environ and still start processes.
_run = ""
_ended: list[str] = []


def child_environment(env: Mapping | None) -> dict:
    """The environment a test's process starts with: ``env`` (None: this process's), marked."""
    given = dict(os.environ if env is None else env)
    added = {RUN_ENV: _run, DEFAULT_PORT_ENV: str(UNREACHABLE_PORT)}
    if any(isinstance(name, bytes) for name in given):
        added = {os.fsencode(name): os.fsencode(value) for name, value in added.items()}
    for name, value in added.items():
        given.setdefault(name, value)
    return given


class ChildPopen(_ORIGINAL_POPEN):
    """``subprocess.Popen`` in a process that runs tests: the command through ``rewrite``, the
    environment through ``child_environment``."""

    def __init__(self, args, *rest, **kwargs):
        rest = list(rest)
        if len(rest) > _ENV_POSITION:
            rest[_ENV_POSITION] = child_environment(rest[_ENV_POSITION])
        else:
            kwargs["env"] = child_environment(kwargs.get("env"))
        cwd = rest[_CWD_POSITION] if len(rest) > _CWD_POSITION else kwargs.get("cwd")
        super().__init__(rewrite(args, cwd), *rest, **kwargs)


def _mark(pid: int) -> str:
    return f"{pid}-{psutil.Process(pid).create_time():.3f}"


def _run_ended(mark: str) -> bool:
    """Whether the run ``mark`` names has no owner any more."""
    pid, _, started = mark.partition("-")
    try:
        return abs(psutil.Process(int(pid)).create_time() - float(started)) > _START_TOLERANCE_S
    except (psutil.NoSuchProcess, ValueError):
        return True
    except psutil.Error:
        return False


def marked_processes(belongs: Callable[[str], bool]) -> list[psutil.Process]:
    """Every other process whose start-up environment holds a run mark ``belongs`` accepts."""
    found = []
    for process in psutil.process_iter():
        if process.pid == os.getpid():
            continue
        try:
            mark = process.environ().get(RUN_ENV)
        except psutil.Error:  # another user's, or gone
            continue
        if mark and belongs(mark):
            found.append(process)
    return found


def _send(process: psutil.Process, marked: set[int], sig: int) -> None:
    """``sig`` to ``process``'s whole group when a marked process leads it, else to it alone.

    A group led by an unmarked process (the owner's, which the scheduler that started the run
    leads) is not the tests' to end.
    """
    try:
        group = os.getpgid(process.pid) if hasattr(os, "getpgid") else None
        if group in marked:
            os.killpg(group, sig)
        else:
            process.send_signal(sig)
    except (ProcessLookupError, PermissionError, psutil.Error):
        pass


def end(processes: list[psutil.Process]) -> list[str]:
    """End ``processes`` (SIGTERM, then SIGKILL after GRACE_S); return what each was running."""
    described = []
    for process in processes:
        try:
            described.append(f"{process.pid}: {' '.join(process.cmdline())[:300]}")
        except psutil.Error:
            described.append(f"{process.pid}: (command unreadable)")
    marked = {process.pid for process in processes}
    # A stopped process (a test froze it) acts on SIGTERM only once continued.
    stopping = [getattr(signal, "SIGCONT", None), signal.SIGTERM]
    for process in processes:
        for sig in filter(None, stopping):
            _send(process, marked, sig)
    _gone, alive = psutil.wait_procs(processes, timeout=GRACE_S)
    for process in alive:
        _send(process, marked, getattr(signal, "SIGKILL", signal.SIGTERM))
    psutil.wait_procs(alive, timeout=GRACE_S)
    return described


def _owns_run(config: pytest.Config) -> bool:
    return not hasattr(config, "workerinput")


def _runs_tests(config: pytest.Config) -> bool:
    return not _owns_run(config) or config.getoption("dist", "no") == "no"


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    global _run
    if _owns_run(config):
        os.environ[RUN_ENV] = _mark(os.getpid())  # before any worker starts: they inherit it
        _ended.extend(f"(an earlier run) {line}" for line in end(marked_processes(_run_ended)))
    else:
        os.environ.setdefault(RUN_ENV, _mark(os.getpid()))
    _run = os.environ[RUN_ENV]
    if _runs_tests(config):
        subprocess.Popen = ChildPopen


def pytest_unconfigure(config: pytest.Config) -> None:
    if subprocess.Popen is ChildPopen:
        subprocess.Popen = _ORIGINAL_POPEN


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """The owner, once every worker is gone: end what this run's tests left running."""
    if _owns_run(session.config):
        _ended.extend(end(marked_processes(_run.__eq__)))


def pytest_terminal_summary(terminalreporter) -> None:
    if _ended:
        terminalreporter.section("processes the tests left running, now ended", yellow=True)
        for line in _ended:
            terminalreporter.line(line)
