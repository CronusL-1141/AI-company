"""Bounded launchctl commands and confirmation of asynchronous job removal."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable

EXECUTABLE = "/bin/launchctl"


def run(*args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [EXECUTABLE, *args], stdin=subprocess.DEVNULL, check=False, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout, env={**os.environ, "LC_ALL": "C"},
    )


def remaining(deadline: float, cap: float) -> float:
    return max(0.0, min(cap, deadline - time.monotonic()))


def wait_for_unload(deadline: float, still_loaded: Callable[[], bool], *, retry: bool = True) -> bool:
    """Return once the caller confirms absence. Identity and probe errors propagate."""
    # bootout can return before the job has finished handling SIGTERM.
    while time.monotonic() < deadline:
        if not still_loaded():
            return True
        if not retry:
            return False
        if delay := remaining(deadline, 0.1):
            time.sleep(delay)
    return False
