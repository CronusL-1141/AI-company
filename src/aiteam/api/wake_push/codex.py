"""The Codex transport: queue the template into a thread with ``codex queue`` (design §5.4).

One child process per push, ``codex queue --thread <thread id> --message <template>``,
its arguments a list (never a shell), stdin empty. It is given QUEUE_TIMEOUT_SECONDS;
past that it is terminated, then killed, and reaped either way. Exit code 0 is
``written``; anything else is ``failed`` (``queue_error``, ``timeout``, or
``codex_cli_missing`` when the program cannot be started), with the first
STDERR_CHARS characters of its standard error, cleaned, in the API log.

What it never does: pass ``--resume`` or ``--remote`` (it does not resume a thread
or start a daemon for the user), retry, or try another way once the child started
(the message may be queued already, and a queue cannot be taken back). It only runs
the public CLI: no app-server socket, no Codex configuration, no hook trust.

The thread id goes on the command line as a canonical UUID only: ``codex queue``
also takes an exact session name there, so anything else could reach a thread the
push was not meant for. Machine check I26, item 9, holds the command's shape.

``TRANSPORT`` is the instance the push package registers for Codex targets
(aiteam.api.wake_push.registry).
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from aiteam import executables
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import codex_home
from aiteam.session_env import scrub_session_env
from aiteam.text_safety import clean_text
from aiteam.types import WakeStage, WakeUnavailable

logger = logging.getLogger(__name__)

# The whole run of one ``codex queue``: it returned in under half a second when measured.
QUEUE_TIMEOUT_SECONDS = 15
# Each of the two waits for the child to end once terminated, then once killed.
STOP_WAIT_SECONDS = 1
STDERR_CHARS = 200

# Where ``codex queue`` has been verified: the terminal UI on macOS and Linux.
VERIFIED_PLATFORMS = ("darwin", "linux")

# Reason codes. TODO(integration): the types.WakeReason members of the same values.
CODEX_CLI_MISSING = "codex_cli_missing"  # no codex to run, or it could not be started
THREAD_INVALID = "thread_invalid"  # the target's id is not a canonical UUID
TEMPLATE_INVALID = "template_invalid"  # the template refused the push (design §5.3)
QUEUE_ERROR = "queue_error"  # codex queue exited non-zero
TIMEOUT = "timeout"  # codex queue ran past QUEUE_TIMEOUT_SECONDS

# The template (design §5.3) for one push to one target: its text, or None when it refuses.
Render = Callable[[Target, Push], str | None]


def thread_problem(thread_id: str) -> str | None:
    """Why ``thread_id`` cannot go on the command line, or None for a canonical UUID."""
    try:
        canonical = str(uuid.UUID(thread_id))
    except ValueError:
        return THREAD_INVALID
    return None if canonical == thread_id else THREAD_INVALID


class CodexTransport:
    """Codex's transport (aiteam.api.wake_push.transport.Transport)."""

    def __init__(self, render: Render) -> None:
        self._render = render
        self._binary: Path | None = None
        self._home: Path | None = None

    async def unavailable(self) -> str | None:
        """Unverified platform, or no codex to run (resolved here, once, for every delivery)."""
        if sys.platform not in VERIFIED_PLATFORMS:
            return WakeUnavailable.PLATFORM_UNSUPPORTED.value
        # Fixed once, absolute: the lookup reads it from the API's folder, the child runs in another.
        home = codex_home().absolute()
        try:
            binary = await asyncio.to_thread(executables.find_codex, home)
        except executables.ExecutableConfigError as exc:
            logger.warning("点名唤醒的 Codex 侧不可用：%s", exc)
            return CODEX_CLI_MISSING
        if binary is None:
            return CODEX_CLI_MISSING
        self._binary, self._home = binary, home
        return None

    async def unreachable(self, target: Target) -> str | None:
        return thread_problem(target.session_id)

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        problem = thread_problem(target.session_id)
        if problem is not None:
            return TransportResult(WakeStage.SKIPPED, problem)
        if self._binary is None or self._home is None:
            logger.error("Codex 传输在 unavailable() 放行之前被调用；本次不投")
            return TransportResult(WakeStage.FAILED, CODEX_CLI_MISSING)
        text = self._render(target, push)
        if text is None:
            return TransportResult(WakeStage.SKIPPED, TEMPLATE_INVALID)
        return await queue(self._binary, self._home, target.session_id, text)


async def queue(binary: Path, home: Path, thread_id: str, text: str) -> TransportResult:
    """Run ``codex queue`` once for the thread, ``home`` as its Codex home."""
    argv = [str(binary), "queue", "--thread", thread_id, "--message", text]
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            # Not the API's own folder, which may have been removed since it started.
            cwd=Path.home(),
            # The Codex home the binary was found for, not the raw variable (it is not
            # expanded by Codex), and no session's variables.
            env={**scrub_session_env(), "CODEX_HOME": str(home)},
        )
    except OSError as exc:
        logger.warning("codex queue 无法启动（%s）：%s", type(exc).__name__, binary)
        return TransportResult(WakeStage.FAILED, CODEX_CLI_MISSING)
    try:
        async with asyncio.timeout(QUEUE_TIMEOUT_SECONDS):
            _, stderr = await process.communicate()
    except TimeoutError:
        logger.warning("codex queue 超过 %s 秒未结束，已终止（线程 %s）", QUEUE_TIMEOUT_SECONDS, thread_id)
        return TransportResult(WakeStage.FAILED, TIMEOUT)
    finally:
        if process.returncode is None:
            # Reaped even when the push itself is cancelled (the API shutting down).
            await asyncio.shield(_stop(process))
    if process.returncode == 0:
        return TransportResult(WakeStage.WRITTEN)
    detail = stderr_excerpt(stderr)
    # TODO(integration): return it as TransportResult(..., detail=detail) for the ledger (S3's field)
    # instead of logging it.
    logger.warning("codex queue 退出码 %s（线程 %s）：%s", process.returncode, thread_id, detail)
    return TransportResult(WakeStage.FAILED, QUEUE_ERROR)


def stderr_excerpt(raw: bytes) -> str:
    """The first STDERR_CHARS characters of a child's standard error, on one clean line."""
    return clean_text(raw[: 4 * STDERR_CHARS].decode("utf-8", "replace"))[:STDERR_CHARS]


async def _stop(process: asyncio.subprocess.Process) -> None:
    """Terminate the child, then kill it; each followed by a bounded wait for its end."""
    for signal_child in (process.terminate, process.kill):
        if process.returncode is not None:
            return
        try:
            signal_child()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), STOP_WAIT_SECONDS)
            return
        except TimeoutError:
            continue
    logger.error("codex queue 子进程（pid %s）终止并强杀后仍未结束", process.pid)


def _render_pending_s4(target: Target, push: Push) -> str | None:
    """Stands in for the template until batch S4's is joined: refuses every push.

    TODO(integration): pass S4's template entry, ``(target, push) -> str | None``,
    where this function is passed below, and delete it.
    """
    return None


TRANSPORT = CodexTransport(render=_render_pending_s4)
