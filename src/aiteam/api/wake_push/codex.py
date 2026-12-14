"""The Codex transport: queue the template into a thread with ``codex queue`` (design §5.4).

One child process per push, ``codex queue --thread <thread id> --message <template>``,
its arguments a list (never a shell), stdin empty. The text is the template's
(aiteam.api.wake_push.template.text_for), in the language the target's host resolves
to. The child is given QUEUE_TIMEOUT_SECONDS; past that it is terminated, then
killed, and reaped either way. Exit code 0 is ``written``. Only an exact
pre-enqueue rejection for a window without a rollout allows a first turn
through its verified native queue. A successful CLI write can return the queue
item ID from its exact same-thread acknowledgment. Diagnostics are never logged or persisted.

``codex queue`` routes the item using the thread's reported ``CODEX_HOME`` and any
``CODEX_SQLITE_HOME`` observed on the target process. The home selects a daemon
and holds configuration that can set the state directory before the environment
is consulted. Each directory must be an existing absolute folder owned by this
process's user. When neither a live observation nor a hook identifies the home,
the job skips the push and records why.
The API chooses the executable from its own environment.

It never passes ``--resume`` or ``--remote``, repeats a possibly successful
write, changes Codex configuration or changes hook trust.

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
import re
import stat
import sys
import uuid
from pathlib import Path

from aiteam import executables
from aiteam.api import codex_views, codex_windows
from aiteam.api.wake_push import codex_first_turn, template
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import codex_home
from aiteam.session_env import scrub_session_env
from aiteam.types import WakeReason, WakeStage, WakeUnavailable

logger = logging.getLogger(__name__)

# The whole run of one ``codex queue``: it returned in under half a second when measured.
QUEUE_TIMEOUT_SECONDS = 15
# Each of the two waits for the child to end once terminated, then once killed.
STOP_WAIT_SECONDS = 1

# Where ``codex queue`` has been verified: the terminal UI on macOS and Linux.
VERIFIED_PLATFORMS = ("darwin", "linux")

HOME_OF_THREAD = "codex_home=thread"

_QUEUE_ACK = re.compile(
    rb"Queued message ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}) for thread ([0-9a-f-]{36})\.\n?"
)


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

    async def unreachable(self, target: Target) -> str | TransportResult | None:
        problem = thread_problem(target.session_id)
        if problem is not None:
            return problem
        if target.codex_window is not None:
            reason = await asyncio.to_thread(
                codex_views.binding_problem, target.session_id, target.codex_window, target.display,
                target.config_dir, refresh=False,
            )
            if reason:
                return TransportResult(WakeStage.SKIPPED, reason)
        return await asyncio.to_thread(home_refusal, _home(target.codex_window, target.config_dir),
                                       target.codex_sqlite_home)

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        problem = thread_problem(target.session_id)
        if problem is not None:
            return TransportResult(WakeStage.SKIPPED, problem)
        reported = await target.read_home(target.session_id) if target.read_home else target.config_dir
        home = _home(target.codex_window, reported)
        refusal = await asyncio.to_thread(home_refusal, home, target.codex_sqlite_home)
        if refusal is not None:
            return refusal
        assert home is not None
        try:
            text = await template.text_for(target, push)
        except template.TemplateInvalidError as exc:
            logger.info("wake push to thread %s not rendered: its %s failed the check", target.session_id[:8], exc)
            return TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
        binary = await _find(_api_home())  # never looked for in a reported home
        if binary is None:
            return TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING, detail=HOME_OF_THREAD)
        result = await queue(binary, home, target.session_id, text,
                             sqlite_home=target.codex_sqlite_home, window=target.codex_window,
                             display=target.display, reported_home=reported)
        return result if result.detail else dataclasses.replace(result, detail=HOME_OF_THREAD)


def home_refusal(home: Path | None, sqlite_home: Path | None = None) -> TransportResult | None:
    """Why the queue directories prevent a push, if any (reads the filesystem)."""
    if home is None:
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_UNKNOWN)
    problem = _directory_problem(home)
    if problem is not None:
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_INVALID, detail=problem)
    if sqlite_home is not None and (problem := _directory_problem(sqlite_home)) is not None:
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_INVALID, detail=f"sqlite home: {problem}")
    return None


def _directory_problem(folder: Path) -> str | None:
    """Return a path-free reason if this folder cannot be used."""
    if not folder.is_absolute():
        return "not an absolute path"
    try:
        info = folder.stat()
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unavailable"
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


def _home(window: codex_windows.WindowTarget | None, reported: Path | None) -> Path | None:
    return window.home_for(reported) if window else reported


def _acknowledged_queue_item(stdout: bytes, thread_id: str) -> str | None:
    match = _QUEUE_ACK.fullmatch(stdout)
    if match is None or match[2] != thread_id.encode():
        return None
    return match[1].decode("ascii")


async def queue(binary: Path, home: Path, thread_id: str, text: str, *,
                sqlite_home: Path | None = None, window: codex_windows.WindowTarget | None = None,
                display: codex_windows.CodexWindow | None = None,
                reported_home: Path | None = None) -> TransportResult:
    """Run ``codex queue`` once with the thread's reported queue directories."""
    if window is not None:
        problem = await asyncio.to_thread(
            codex_views.binding_problem, thread_id, window, display, reported_home or home, refresh=True,
        )
        if problem:
            return TransportResult(WakeStage.SKIPPED, problem)
    argv = [str(binary), "queue", "--thread", thread_id, "--message", text]
    env = scrub_session_env()
    env["CODEX_HOME"] = str(home)
    env.pop("CODEX_SQLITE_HOME", None)
    if sqlite_home is not None:
        env["CODEX_SQLITE_HOME"] = str(sqlite_home)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if window is not None else asyncio.subprocess.DEVNULL,
            # Not the API's own folder, which may have been removed since it started.
            cwd=Path.home(),
            env=env,
        )
    except OSError as exc:
        logger.warning("codex queue 无法启动（%s）：%s", type(exc).__name__, binary)
        return TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING)
    try:
        async with asyncio.timeout(QUEUE_TIMEOUT_SECONDS):
            stdout, diagnostic = await process.communicate()
    except TimeoutError:
        logger.warning("codex queue 超过 %s 秒未结束，已终止（线程 %s）", QUEUE_TIMEOUT_SECONDS, thread_id)
        return TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT)
    finally:
        if process.returncode is None:
            # Reaped even when the push itself is cancelled (the API shutting down).
            await asyncio.shield(_stop(process))
    if process.returncode == 0:
        return TransportResult(WakeStage.WRITTEN, queue_item_id=_acknowledged_queue_item(stdout, thread_id))
    if (process.returncode == 1 and window is not None and display is not None
            and window.codex_home == home and window.window_unambiguous and diagnostic
            and codex_first_turn.is_missing_rollout(diagnostic.decode("utf-8", "replace"), thread_id)):
        return await codex_first_turn.queue_first_turn(
            window, text, verify_live=lambda owner: codex_views.binding_problem(
                thread_id, owner, display, reported_home or home, refresh=True,
            ) is None,
        )
    logger.warning("codex queue 退出码 %s（线程 %s）", process.returncode, thread_id)
    return TransportResult(WakeStage.FAILED, WakeReason.QUEUE_ERROR)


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
