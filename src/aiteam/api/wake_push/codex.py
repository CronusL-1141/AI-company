"""The Codex transport: queue the template into a thread with ``codex queue`` (design §5.4).

One child process per push, ``codex queue --thread <thread id> --message <template>``,
its arguments a list (never a shell), stdin empty. The text is the template's
(aiteam.api.wake_push.template.text_for), in the language the target's host resolves
to. The child is given QUEUE_TIMEOUT_SECONDS; past that it is terminated, then
killed, and reaped either way. Exit code 0 is ``written``; anything else is
``failed`` (``queue_error``, ``timeout``, or ``codex_cli_missing`` when the program
cannot be found or started). A ``queue_error`` carries the start of the child's
standard error, cleaned, in the ledger row's detail.

``codex queue`` puts the item in the queue of the Codex home it runs with
(``<home>/queue_1.sqlite``), and a thread only reads its own process's home. So
the child runs with the thread's own Codex home, the one its hooks reported
(``Target.config_dir``), whatever the API's environment says: an API started from
a session with another CODEX_HOME would otherwise queue where the thread never
looks. A reported home is used only when it is an existing folder this process's
user owns; a thread whose hooks never reported one (an older adapter), or reported
one that fails that, gets the API's own. The ledger row's detail says which, and
why (HOME_OF_THREAD, HOME_OF_API). The reported home is only the child's
CODEX_HOME: the program is the codex the API's own environment finds, so a reported
path never chooses what runs.

What it never does: pass ``--resume`` or ``--remote`` (it does not resume a thread
or start a daemon for the user), retry, or try another way once the child started
(the message may be queued already, and a queue cannot be taken back). It only runs
the public CLI: no app-server socket, no Codex configuration, no hook trust.

The thread id goes on the command line as a canonical UUID only: ``codex queue``
also takes an exact session name there, so anything else could reach a thread the
push was not meant for. Machine check I26 holds the command's shape (item 9) and
that its text comes from the template only (item 3).

``TRANSPORT`` is the instance the push package registers for Codex targets
(aiteam.api.wake_push.registry).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import stat
import sys
import uuid
from pathlib import Path

from aiteam import executables
from aiteam.api.wake_push import template
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import codex_home
from aiteam.session_env import scrub_session_env
from aiteam.storage.wake_push import DETAIL_MAX_CHARS
from aiteam.text_safety import clean_text
from aiteam.types import WakeReason, WakeStage, WakeUnavailable

logger = logging.getLogger(__name__)

# The whole run of one ``codex queue``: it returned in under half a second when measured.
QUEUE_TIMEOUT_SECONDS = 15
# Each of the two waits for the child to end once terminated, then once killed.
STOP_WAIT_SECONDS = 1

# Where ``codex queue`` has been verified: the terminal UI on macOS and Linux.
VERIFIED_PLATFORMS = ("darwin", "linux")

# The ledger row's detail: which Codex home the delivery ran with.
HOME_OF_THREAD = "codex_home=thread"  # the one the thread's own hooks reported
HOME_OF_API = "codex_home=api"  # the API's own: the thread's hooks never reported one, or one unusable


def thread_problem(thread_id: str) -> WakeReason | None:
    """Why ``thread_id`` cannot go on the command line, or None for a canonical UUID."""
    try:
        canonical = str(uuid.UUID(thread_id))
    except ValueError:
        return WakeReason.THREAD_INVALID
    return None if canonical == thread_id else WakeReason.THREAD_INVALID


class CodexTransport:
    """Codex's transport (aiteam.api.wake_push.transport.Transport); it keeps nothing between deliveries."""

    async def unavailable(self) -> str | None:
        """Unverified platform, or no codex the API could run for its own Codex home."""
        if sys.platform not in VERIFIED_PLATFORMS:
            return WakeUnavailable.PLATFORM_UNSUPPORTED
        return None if await _find(_api_home()) is not None else WakeUnavailable.CODEX_CLI_MISSING

    async def unreachable(self, target: Target) -> str | None:
        return thread_problem(target.session_id)

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        problem = thread_problem(target.session_id)
        if problem is not None:
            return TransportResult(WakeStage.SKIPPED, problem)
        try:
            text = await template.text_for(target, push)
        except template.TemplateInvalidError as exc:
            logger.info("wake push to thread %s not rendered: its %s failed the check", target.session_id[:8], exc)
            return TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
        home, said = await asyncio.to_thread(_home_for, target)
        binary = await _find(_api_home())  # never looked for in a reported home
        if binary is None:
            return TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING, detail=said)
        result = await queue(binary, home, target.session_id, text)
        detail = f"{said}; {result.detail}"[:DETAIL_MAX_CHARS] if result.detail else said
        return dataclasses.replace(result, detail=detail)


def _home_for(target: Target) -> tuple[Path, str]:
    """The Codex home to queue with and the detail saying which (reads the folder: on a thread)."""
    if target.config_dir is None:
        return _api_home(), HOME_OF_API
    problem = _home_problem(target.config_dir)
    if problem is not None:
        return _api_home(), f"{HOME_OF_API} (reported home {problem})"
    return target.config_dir, HOME_OF_THREAD


def _home_problem(home: Path) -> str | None:
    """Why a reported Codex home is not used, or None for an existing folder this process's user owns."""
    try:
        info = os.stat(home)
    except OSError:
        return "missing"
    if not stat.S_ISDIR(info.st_mode):
        return "not a directory"
    return None if info.st_uid == os.getuid() else "not owned by this user"


def _api_home() -> Path:
    # Absolute: the lookup reads it from the API's folder, the child runs in another.
    return codex_home().absolute()


async def _find(home: Path) -> Path | None:
    """The codex to run with this Codex home, or None (the lookup reads files: on a thread)."""
    try:
        return await asyncio.to_thread(executables.find_codex, home)
    except executables.ExecutableConfigError as exc:
        logger.warning("点名唤醒的 Codex 侧不可用：%s", exc)
        return None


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
        return TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING)
    try:
        async with asyncio.timeout(QUEUE_TIMEOUT_SECONDS):
            _, stderr = await process.communicate()
    except TimeoutError:
        logger.warning("codex queue 超过 %s 秒未结束，已终止（线程 %s）", QUEUE_TIMEOUT_SECONDS, thread_id)
        return TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT)
    finally:
        if process.returncode is None:
            # Reaped even when the push itself is cancelled (the API shutting down).
            await asyncio.shield(_stop(process))
    if process.returncode == 0:
        return TransportResult(WakeStage.WRITTEN)
    logger.warning("codex queue 退出码 %s（线程 %s），标准错误开头记在台账行的 detail", process.returncode, thread_id)
    return TransportResult(WakeStage.FAILED, WakeReason.QUEUE_ERROR, detail=stderr_excerpt(stderr))


def stderr_excerpt(raw: bytes) -> str:
    """The first DETAIL_MAX_CHARS characters of a child's standard error, on one clean line."""
    return clean_text(raw[: 4 * DETAIL_MAX_CHARS].decode("utf-8", "replace"))[:DETAIL_MAX_CHARS]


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


TRANSPORT = CodexTransport()
