"""What one judgement may ask the disk and git, under its one deadline.

Every guard that reads a tool call looks through a Look: each look at the disk checks
the deadline first and says what it is about to do, so a judgement that runs out of
time says where it was. A look that blocks (a listing on a hung mount) cannot be cut
from here; judge.in_time answers without it.
"""

from __future__ import annotations

import contextlib
import glob
import os
import signal
import subprocess
import time
from collections.abc import Callable

# git's answer when the probe never ran to completion (git missing, timeout, OS error).
# Distinct from a non-zero exit code, which means git ran and answered: read as one, "git
# is not on PATH" looks like "not a repository", and a hung git waved dirty worktrees through.
DID_NOT_RUN = -1

# Variables that would point a probe at another repository than the directory it is given:
# the service may have been started from inside a git hook, whose environment sets them.
_REPOSITORY_VARIABLES = frozenset({
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE",
    "GIT_PREFIX",
})


class OutOfTimeError(Exception):
    """The deadline passed while a line was still being read or a place looked at; `stage` says where."""

    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


class Look:
    """The disk and git, as one judgement may ask them: until `deadline` (time.monotonic; None for no limit)."""

    def __init__(self, deadline: float | None = None, on_step: Callable[[str], None] | None = None):
        self.deadline = deadline
        self.memo: dict = {}  # what this judgement has read of its line already (line_walk.readings)
        self.note = on_step or (lambda stage: None)  # told every step as it starts

    def at(self, stage: str) -> None:
        """About to do `stage`; past the deadline, stop here instead."""
        self.note(stage)
        remaining = self.remaining()
        if remaining is not None and remaining <= 0:
            raise OutOfTimeError(stage)

    def remaining(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    def is_dir(self, path: str) -> bool:
        self.at(f"检查目录 {path}")
        return os.path.isdir(path)

    def real(self, path: str) -> str:
        self.at(f"解析路径 {path}")
        return os.path.realpath(path)

    def is_linked_worktree(self, path: str) -> bool:
        """A linked worktree's root, told without git: only there `.git` is a file (a gitdir pointer)."""
        self.at(f"检查目录 {path}")
        return os.path.isfile(os.path.join(path, ".git"))

    def child_dirs(self, path: str) -> list[str]:
        self.at(f"列出目录 {path}")
        try:
            names = os.listdir(path)
        except OSError:
            return []
        return sorted(child for child in (os.path.join(path, name) for name in names) if self.is_dir(child))

    def dirs_matching(self, pattern: str) -> list[str]:
        stage = f"展开通配 {pattern}"
        self.at(stage)
        matches = []
        for match in glob.iglob(pattern):
            self.at(stage)
            if os.path.isdir(match):
                matches.append(match)
        return matches

    def git(self, args: list[str], cwd: str, timeout: float = 5.0, stdin_text: str | None = None) -> tuple[int, str]:
        """Run a read-only git command: (exit code or DID_NOT_RUN, stripped stdout).

        Never outlives the deadline: a probe gets what is left of it, and none starts once
        it has passed. A probe out of time is killed with its process group: a grandchild
        left holding the output pipes would block the read past the timeout. `stdin_text`
        feeds `git rev-list --stdin`, whose exclusion list can hold hundreds of refs.
        """
        self.note(f"git {' '.join(args[:2])}（{cwd}）")
        remaining = self.remaining()
        if remaining is not None:
            if remaining <= 0:
                return DID_NOT_RUN, ""
            timeout = min(timeout, remaining)
        env = {name: value for name, value in os.environ.items() if name not in _REPOSITORY_VARIABLES}
        try:
            probe = subprocess.Popen(
                ["git", "-C", cwd, *args],
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                start_new_session=(os.name == "posix"),
            )
        except Exception:  # noqa: BLE001 - whatever kept it from starting, the probe did not run
            return DID_NOT_RUN, ""
        try:
            out, _err = probe.communicate(input=stdin_text, timeout=timeout)
        except Exception:  # noqa: BLE001 - out of time, or output that is not text: no answer
            _kill(probe)
            return DID_NOT_RUN, ""
        return probe.returncode, (out or "").strip()


def _kill(probe: subprocess.Popen) -> None:
    """Kill a git probe and everything it spawned, then reap it briefly."""
    try:
        if os.name == "posix":
            os.killpg(probe.pid, signal.SIGKILL)
        else:
            probe.kill()
    except OSError:
        with contextlib.suppress(OSError):
            probe.kill()
    with contextlib.suppress(Exception):
        probe.communicate(timeout=0.2)
