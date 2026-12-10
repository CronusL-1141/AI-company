"""What is left of a one-shot child after its exchange: its process, and this process's descriptors."""

from __future__ import annotations

import os


def exists(pid: int) -> bool:
    """Whether ``pid`` still exists: a killed child not yet reaped (a zombie) still does."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def open_fds() -> set[str]:
    """This process's open file descriptors; a pipe to a child still open is among them."""
    return set(os.listdir("/dev/fd"))
