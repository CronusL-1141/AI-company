"""A hung test fails within the hard timeout, with every stack printed, instead of holding the run.

The inner runs load the plugin the way this suite does, as a plugin from tests/, in a
scratch directory of their own, with a limit of LIMIT seconds.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import hard_timeout
import pytest

TESTS = Path(__file__).resolve().parents[1]
LIMIT = "1"
HUNG_TESTS = '''import asyncio
import threading


def test_waits_forever():
    threading.Event().wait()


async def _forever():
    await asyncio.Event().wait()


def test_loop_waits_forever():
    asyncio.run(_forever())


def test_after_them():
    pass
'''
UNREACHABLE_TEST = '''import signal
import threading


def test_ignores_the_interrupt():
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, lambda *_: None)
    threading.Event().wait()


def test_never_reached():
    pass
'''
LEFT_THREAD_TEST = '''import threading


def test_leaves_a_thread_behind():
    threading.Thread(target=threading.Event().wait).start()
    threading.Event().wait()
'''


def _run(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PY_COLORS", "FORCE_COLOR"}}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS), env.get("PYTHONPATH")]))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "hard_timeout", "-p", "no:cacheprovider", "--color=no",
         "-o", f"hard_timeout={LIMIT}", "-q", *args],
        cwd=directory, env=env, capture_output=True, text=True, timeout=120,
    )


def test_the_suite_registers_the_plugin(request):
    assert request.config.pluginmanager.is_registered(hard_timeout)


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="no signal to send a thread: the process is ended")
def test_a_hung_test_fails_with_its_stacks_and_the_run_goes_on(tmp_path):
    (tmp_path / "test_hung.py").write_text(HUNG_TESTS, encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 failed, 1 passed" in result.stdout, result.stdout
    for name in ("test_waits_forever", "test_loop_waits_forever"):
        assert f"Failed: hard timeout: test_hung.py::{name} still running after {LIMIT}s" in result.stdout
        # Where it waited, printed before the interrupt unwound it.
        assert f"in {name}" in result.stderr, result.stderr
    # The loop's thread only shows the loop waiting; its task shows on what.
    assert "1 unfinished tasks" in result.stderr and "in _forever" in result.stderr, result.stderr


def test_a_test_the_interrupt_does_not_end_ends_its_process(tmp_path):
    (tmp_path / "test_unreachable.py").write_text(UNREACHABLE_TEST, encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "test_unreachable.py::test_ignores_the_interrupt still running" in result.stderr
    assert "ending process" in result.stderr and "in test_ignores_the_interrupt" in result.stderr, result.stderr
    assert "passed" not in result.stdout, result.stdout


def test_under_xdist_the_test_a_worker_ended_in_is_reported_once_and_its_file_goes_on(tmp_path):
    (tmp_path / "test_unreachable.py").write_text(UNREACHABLE_TEST, encoding="utf-8")
    # Two workers, not a count picked for speed: with one, xdist 3.8 never ends a run whose
    # worker crashed under --dist loadfile.
    result = _run(tmp_path, "-n", "2", "--dist", "loadfile")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "crashed while running 'test_unreachable.py::test_ignores_the_interrupt'" in result.stdout, result.stdout
    assert "1 failed, 1 passed" in result.stdout, result.stdout


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="no signal to send a thread: the process is ended")
def test_a_process_a_failed_test_keeps_from_exiting_is_ended(tmp_path):
    (tmp_path / "test_left_thread.py").write_text(LEFT_THREAD_TEST, encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 failed" in result.stdout, result.stdout
    # The thread it left would hold the exit forever.
    held = "the exit of a process whose test test_left_thread.py::test_leaves_a_thread_behind was failed still running"
    assert held in result.stderr and "ending process" in result.stderr, result.stderr
