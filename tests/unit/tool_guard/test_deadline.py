"""One judgement's deadline: what a refusal on time tells the model, and that no git probe outlives it."""

from __future__ import annotations

import os
import time

import pytest

from aiteam.services.tool_guard import teardowns
from aiteam.services.tool_guard.look import DID_NOT_RUN, Look
from aiteam.services.tool_guard.verdicts import Limit

from ._guarding import guard
from ._repos import git, init_repo

_SINGLE_TARGET, _MANY_TARGETS = "只拆一个目标仍然超时", "请分批"


@pytest.mark.parametrize("cmd, single", [
    pytest.param("git branch -D t0", True, id="one-ref"),
    pytest.param("git worktree remove .worktrees/w0", True, id="one-worktree"),
    pytest.param("git branch -D t0 t1", False, id="two-refs"),
    pytest.param("git worktree remove .worktrees/w0; git branch -D t1", False, id="worktree-plus-ref"),
])
def test_a_refusal_on_time_tells_the_way_out(tmp_path, monkeypatch, cmd, single):
    """Splitting the command helps several targets; a single one that is too slow is checked by hand."""
    main = tmp_path / "main"
    init_repo(main)
    for n in range(2):
        git(["worktree", "add", "-q", f".worktrees/w{n}", "-b", f"t{n}"], main)
    plan = teardowns.plan_teardowns

    def planned(look, *args):
        read = plan(look, *args)
        look.deadline = time.monotonic() - 1  # it passes once the line is read, before the first probe
        return read

    monkeypatch.setattr(teardowns, "plan_teardowns", planned)
    refused, message, _ = guard(cmd, main, Limit(host_s=10, answer_s=8))
    assert refused and "超时" in message and "判为拆除的依据：" in message, message
    assert (_SINGLE_TARGET in message, _MANY_TARGETS in message) == (single, not single), message


@pytest.mark.skipif(os.name != "posix", reason="a shell script stands in for git")
def test_a_probe_is_killed_at_the_deadline_with_all_it_started(tmp_path, monkeypatch):
    """A grandchild left holding the output pipe would block the read long past the deadline."""
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(f"#!/bin/sh\necho started > {tmp_path}/started\nsleep 30 &\nwait\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    started = time.monotonic()
    assert Look(started + 1.0).git(["status"], str(tmp_path)) == (DID_NOT_RUN, "")
    assert time.monotonic() - started < 15
    assert (tmp_path / "started").exists()
