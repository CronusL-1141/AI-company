"""Judging a tool call before it runs, in time and off the event loop.

The caller hands over facts, never a hook payload: what is about to run or be written,
where, for which session, and how long its host waits. A shell command is read by the
guards in a fixed order (reminders, secret files, teardowns, commits); the first that
refuses ends it.

A judgement that takes too long is answered for: a command that spells out a teardown is
refused, because a host that gets no answer runs it unassessed; anything else is never
refused on time. The guards check their deadline between steps; a step that blocks (a
listing on a hung mount) cannot be cut, so each judgement has a thread of its own, left
behind when it is late. A thread, not a process: reading a line costs 0.1 ms typically and
0.3 s at the longest line that is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import TypeVar

from aiteam.services.tool_guard import advice, commit_guard, secret_files, teardown_guard, teardowns
from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.branch_claim import Committer
from aiteam.services.tool_guard.look import Look
from aiteam.services.tool_guard.verdicts import BranchSwitch, Host, Judgement, Limit, RefusedError

logger = logging.getLogger(__name__)

# How long past its deadline a judgement may still answer for itself, with the fuller message.
GRACE_S = 0.25


@dataclass(frozen=True)
class ShellCommand:
    """A command line about to run."""

    command: str
    cwd: str  # "" when the host did not say
    committer: Committer
    host: Host


class Judging:
    """One command's judgement under way. Another thread may ask what to answer while it is stuck."""

    def __init__(self, call: ShellCommand, limit: Limit):
        self.call, self.limit = call, limit
        self.look = Look(time.monotonic() + limit.answer_s, self._at)
        self.step = ""  # what it is doing, or did last
        self.due: dict[str, str] | None = None  # the guards this command is for, each with why, once known
        self.guard = ""  # the one at work
        self.done: set[str] = set()  # those that have answered
        self.said: list[str] = []

    def _at(self, step: str) -> None:
        self.step = step

    @contextlib.contextmanager
    def _at_work(self, guard: str) -> Iterator[None]:
        self.guard = guard
        try:
            yield
        finally:
            self.done.add(guard)
            self.guard = ""

    def run(self) -> Judgement:
        try:
            return self._run()
        except RefusedError as refused:
            return Judgement(refusal=refused.refusal)
        except Exception as exc:  # noqa: BLE001 - a defect must not let a teardown through, nor stop anything else
            logger.exception("tool guard failed")
            if "S4" in (self.due or {}) and "S4" not in self.done:
                return Judgement(refusal=teardowns.unread(f"判定这条命令时出错（{type(exc).__name__}）").refusal)
            return Judgement(advice=tuple(self.said))

    def _run(self) -> Judgement:
        cmd, cwd = self.call.command, self.call.cwd
        self.due = lx.guards_due(cmd)
        switches: list[BranchSwitch] = []
        self.said += advice.on_command(cmd)
        self.said += secret_files.check(cmd, cwd)
        if "S4" in self.due:
            with self._at_work("S4"):
                self.said += teardowns.check(self.look, cmd, cwd, self.due["S4"], self.call.host, self.limit)
        if "S5" in self.due:
            with self._at_work("S5"):
                said, switches = commit_guard.check(self.look, cmd, cwd, self.call.committer)
                self.said += said
        return Judgement(advice=tuple(self.said), switches=tuple(switches))

    def out_of_time(self) -> Judgement:
        """The answer for a judgement that has not come to one: by the guard at work, else the first still due."""
        due = lx.guards_due(self.call.command) if self.due is None else self.due
        stage = self.step or "开始评估之前"
        guard = self.guard or next((guard for guard in due if guard not in self.done), "")
        logger.warning("tool guard out of time (%.1fs) in %s: %s", self.limit.answer_s, guard or "no guard", stage)
        if guard == "S4":
            return Judgement(refusal=teardown_guard.out_of_time(stage, due.get("S4", "")).refusal)
        said = tuple(self.said)
        if guard == "S5":
            said += (commit_guard.unfinished(f"评估超时（卡在：{stage}）"),)
        return Judgement(advice=said)


async def judge_command(call: ShellCommand, limit: Limit) -> Judgement:
    """The judgement of a shell command, within `limit.answer_s` and a grace."""
    judging = Judging(call, limit)
    return await in_time(judging.run, limit.answer_s + GRACE_S, judging.out_of_time)


async def judge_write(file_path: str, content: str, limit: Limit) -> Judgement:
    """Reminders about a file about to be written with `content`; nothing refuses a write."""
    said = await in_time(partial(advice.on_write, file_path, content), limit.answer_s, list)
    return Judgement(advice=tuple(said))


T = TypeVar("T")


async def in_time(work: Callable[[], T], seconds: float, otherwise: Callable[[], T]) -> T:
    """What blocking `work` comes to; `otherwise()` when it fails, or once `seconds` are over and it is left behind.

    Each has a thread of its own that nothing else waits for, with the caller's context
    variables. Not the default executor: a few judgements stuck on a hung disk would take
    its threads from every other request, and a process on its way out would wait for them.
    """
    try:
        async with asyncio.timeout(seconds):
            return await _in_own_thread(work)
    except TimeoutError:
        return otherwise()
    except Exception:  # noqa: BLE001 - the caller's answer must go out whatever became of this part of it
        logger.exception("tool guard: %r failed", work)
        return otherwise()


async def _in_own_thread(work: Callable[[], T]) -> T:
    loop, context = asyncio.get_running_loop(), contextvars.copy_context()
    answered: asyncio.Future[T] = loop.create_future()

    def deliver(result: T | None, error: BaseException | None) -> None:
        if answered.done():
            return  # late: the answer was given without it
        if error is None:
            answered.set_result(result)
        else:
            answered.set_exception(error)

    def body() -> None:
        result, error = None, None
        try:
            result = context.run(work)
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting request
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop is closed: nobody waits any more
            loop.call_soon_threadsafe(deliver, result, error)

    threading.Thread(target=body, name="tool-guard", daemon=True).start()
    return await answered
