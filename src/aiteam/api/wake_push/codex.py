"""Submit one unread reminder to the bound Codex thread (task 17666122).

An explicitly launched, verified local backend can append to a running
turn or resume the native queue after interruption. A new mention can offer
the same queued pointer to an independent Orca pane if its input is now empty.
No uncertain write is repeated via the CLI.

An independent Orca pane can accept a pointer after local binding and empty-input checks.
Otherwise one process runs ``codex queue --thread <thread id> --message <template>``,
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
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from aiteam import executables
from aiteam.api import codex_homes, codex_views, codex_windows
from aiteam.api.wake_push import codex_first_turn, codex_protocol, codex_queue_observation, orca, template
from aiteam.api.wake_push.codex_native_queue import is_queue_id
from aiteam.api.wake_push.codex_withdraw import withdraw
from aiteam.api.wake_push.reservations import Reservation, Reservations
from aiteam.api.wake_push.transport import Push, Target, Transport, TransportResult
from aiteam.clock import utc_now
from aiteam.paths import codex_home
from aiteam.session_env import scrub_session_env
from aiteam.types import WakeReason, WakeStage, WakeUnavailable, mention_target

if TYPE_CHECKING:
    from aiteam.storage.wake_push import WakePushStore
    from aiteam.types import WakeDelivery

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


class CodexReservations(Reservations):
    """A merge may bring the same pointer forward, never enqueue another copy."""

    def __init__(self) -> None:
        self._resuming: set[str] = set()

    async def reserve(self, store: WakePushStore, target: Target, rows: list[WakeDelivery]) -> Reservation:
        if not target.receipt_id:
            return await super().reserve(store, target, rows)
        view = target.display
        hint = view and view.launch_source == "orca" and view.mode == "standalone"
        fields = {"codex_wake_id": target.receipt_id, "codex_hint_pending": True if hint else None}
        writer = target.codex_window
        check = None
        if writer and view and writer.thread_id == target.session_id == view.thread_id and writer.routing_known:
            check = partial(asyncio.to_thread, codex_queue_observation.still_queued, writer)
        ids, merged = await store.reserve_codex([row.model_copy(update=fields) for row in rows], queue_check=check)
        if merged and ids:
            return Reservation(ids, after_merge=partial(self._resume, store, target, ids[0]))
        return Reservation(ids, default_route="queue_only")

    async def _resume(self, store: WakePushStore, target: Target, row_id: str, transport: Transport) -> None:
        view = target.display
        if not (view and target.window_id and isinstance(transport, CodexTransport)):
            return
        if not view.shared_socket and not view.orca_pane:
            return
        thread = target.session_id
        if thread in self._resuming:
            return
        self._resuming.add(thread)
        try:
            if not view.shared_socket:
                await self._offer_queued(store, target, row_id, target.window_id, transport)
                return
            pending = partial(store.queued_reminder, row_id, target.window_id)
            if await pending() and await transport.resume(target, pending):
                await store.record_queue_resume(row_id)
        finally:
            self._resuming.remove(thread)

    @staticmethod
    async def _offer_queued(store: WakePushStore, target: Target, row_id: str, window_id: str,
                            transport: CodexTransport) -> None:
        lookup = partial(store.queued_orca_pointer, row_id, window_id)
        root = await lookup()
        if (not root or root.target_session_id != target.session_id or root.project_id != target.project_id
                or thread_problem(target.session_id)):
            return

        async def pending() -> bool:
            latest = await lookup()
            return latest is not None and latest.id == root.id and latest.codex_wake_id == root.codex_wake_id

        existing = dataclasses.replace(target, receipt_id=root.codex_wake_id)
        outcome = await transport.offer_orca(existing, root, pending)
        # A refusal or a stale binding leaves the original queue and its receipt intact.
        if isinstance(outcome, TransportResult) and outcome.codex_route:
            await store.finish_many(
                [row_id], outcome.stage, reason=outcome.reason, at=utc_now(), target_idle=outcome.target_idle,
                queue_item_id=root.queue_item_id, codex_route=outcome.codex_route,
            )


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
            problem = await asyncio.to_thread(
                codex_views.binding_problem, target.session_id, target.codex_window, target.display,
                target.config_dir, refresh=False,
            )
            if problem:
                return TransportResult(WakeStage.SKIPPED, problem.reason, detail=problem.detail)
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
        view, writer = target.display, target.codex_window
        try:
            text = await template.text_for(target, push)
        except template.TemplateInvalidError as exc:
            logger.info("wake push to thread %s not rendered: its %s failed the check", target.session_id[:8], exc)
            return TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
        if view and view.shared_socket is not None:
            if not writer or not view.launch_id or not push.codex_wake_id:
                return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_WINDOW_UNKNOWN)

            return await codex_protocol.submit(
                view.shared_socket, target.session_id, text, push.codex_wake_id,
                expected_peer_pid=writer.pid, verify=partial(_still_bound, target, writer, view),
            )

        fallback = await self.offer_orca(target, push)
        if isinstance(fallback, TransportResult):
            return fallback

        binary = await _find(_api_home())  # never looked for in a reported home
        if binary is None:
            return TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING, detail=HOME_OF_THREAD)
        result = await queue(binary, home, target.session_id, text,
                             sqlite_home=target.codex_sqlite_home, window=target.codex_window,
                             display=target.display, reported_home=reported)
        if fallback and result.stage == WakeStage.WRITTEN:
            return dataclasses.replace(result, detail=fallback.value)
        return result if result.detail else dataclasses.replace(result, detail=HOME_OF_THREAD)

    @staticmethod
    async def withdraw_acknowledged(store: WakePushStore, target: Target, rows: list[WakeDelivery]) -> None:
        """Match the current lock holder, native submission ID and exact original input."""
        writer, view = target.codex_window, target.display
        if not writer or not view or not writer.codex_home or not target.window_id or thread_problem(target.session_id):
            logger.warning("Codex wake withdrawal stopped stage=window reason=incomplete_target")
            return
        candidates, expected = _withdrawal_inputs(rows, target)
        if not expected:
            logger.warning("Codex wake withdrawal stopped stage=receipt reason=no_verified_pointer")
            return
        if await asyncio.to_thread(home_refusal, writer.codex_home, writer.sqlite_home):
            logger.warning("Codex wake withdrawal stopped stage=home reason=invalid_directory")
            return
        if not await _still_bound(target, writer, view):
            logger.warning("Codex wake withdrawal stopped stage=window reason=binding_changed")
            return
        # The API installation may speak an older queue protocol. The fresh
        # binding check above verifies the lock owner's executable as well.
        binary = writer.executable
        if not binary or not binary.is_absolute() or not await asyncio.to_thread(executables.is_executable, binary):
            logger.warning("Codex wake withdrawal stopped stage=writer_binary reason=unavailable")
            return

        async def close_group(key: str) -> bool:
            if not await _still_bound(target, writer, view):
                return False
            return await store.claim_acknowledged_queue(candidates[key])

        env = _queue_environment(writer.codex_home, writer.sqlite_home)
        env["HOME"] = str(Path.home())
        deleted = await withdraw(binary, env, target.session_id, expected,
                                 claim=close_group, on_absent=close_group)
        for key in deleted:
            await store.record_withdrawn(candidates[key])

    @staticmethod
    async def offer_orca(target: Target, push: Push | WakeDelivery,
                         pending: Callable[[], Awaitable[bool]] | None = None,
                         ) -> TransportResult | orca.QueueFallback | None:
        """Try only direct input. A merged reminder has already been queued."""
        view, writer = target.display, target.codex_window
        if (view and view.launch_source == "orca" and view.mode == "standalone"
                and push.codex_wake_id and target.receipt_id == push.codex_wake_id):
            if (writer and view.orca_pane and writer.kind == "standalone" and writer.window_unambiguous
                    and view.pid == writer.pid and view.process_start_token == writer.process_start_token):
                try:
                    return await orca.submit(
                        view.orca_pane, writer, template.orca_pointer(push.codex_wake_id),
                        verify=partial(_still_bound, target, writer, view, pending),
                    )
                except codex_protocol.HomeConflictError as conflict:
                    return conflict.refusal()
            return orca.QueueFallback.WINDOW
        return None

    async def resume(self, target: Target, pending: Callable[[], Awaitable[bool]]) -> bool:
        """A follow-up accepts no message or text and cannot fall back to a new submission."""
        view, writer = target.display, target.codex_window
        if not (view and view.shared_socket and view.launch_id and writer and target.receipt_id):
            return False
        if thread_problem(target.session_id):
            return False
        reported = await target.read_home(target.session_id) if target.read_home else target.config_dir
        if await asyncio.to_thread(home_refusal, _home(writer, reported), target.codex_sqlite_home):
            return False

        async def verify() -> bool:
            return await pending() and await _still_bound(target, writer, view)

        return await codex_protocol.resume_pending(
            view.shared_socket, target.session_id, expected_peer_pid=writer.pid, verify=verify,
        )


async def _still_bound(target: Target, writer: codex_windows.WindowTarget, view: codex_windows.CodexWindow,
                       pending: Callable[[], Awaitable[bool]] | None = None) -> bool:
    latest = await target.read_home(target.session_id) if target.read_home else target.config_dir
    problem = await asyncio.to_thread(
        codex_views.binding_problem, target.session_id, writer, view, latest, refresh=True,
    )
    if problem and problem.reason == WakeReason.CODEX_HOME_CONFLICT:
        raise codex_protocol.HomeConflictError(problem.detail)
    return problem is None and (pending is None or await pending())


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


def _withdrawal_inputs(
    rows: list[WakeDelivery], target: Target,
) -> tuple[dict[str, WakeDelivery], dict[str, frozenset[str]]]:
    """Queue IDs belong to the thread, even if its window has since changed."""
    candidates: dict[str, WakeDelivery] = {}
    expected: dict[str, frozenset[str]] = {}
    for row in rows:
        key, wake_id = row.queue_item_id, row.codex_wake_id
        if (row.project_id != target.project_id or row.target_session_id != target.session_id or not key or not wake_id
                or not is_queue_id(key) or not is_queue_id(wake_id)):
            continue
        try:
            texts = template.queued_pointers(row.channel, wake_id, mention_target(row.mention), row.project_id)
        except template.TemplateInvalidError:
            continue
        if key in candidates and candidates[key].codex_wake_id != wake_id:
            return {}, {}
        candidates[key] = row
        expected[key] = expected.get(key, frozenset()) | texts
    return candidates, expected


def _queue_environment(home: Path, sqlite_home: Path | None) -> dict[str, str]:
    """Give both queue operations the same verified storage environment."""
    env = scrub_session_env()
    env["CODEX_HOME"] = str(home)
    env.pop("CODEX_SQLITE_HOME", None)
    if sqlite_home is not None:
        env["CODEX_SQLITE_HOME"] = str(sqlite_home)
    return env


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
            return TransportResult(WakeStage.SKIPPED, problem.reason, detail=problem.detail)
    argv = [str(binary), "queue", "--thread", thread_id, "--message", text]
    env = _queue_environment(home, sqlite_home)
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
            and window.codex_home is not None and window.window_unambiguous and diagnostic
            and codex_first_turn.is_missing_rollout(diagnostic.decode("utf-8", "replace"), thread_id)
            and await asyncio.to_thread(codex_homes.same_directory, window.codex_home, home)):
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
RESERVATIONS = CodexReservations
