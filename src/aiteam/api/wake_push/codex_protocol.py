"""Wake a thread on its owner-registered Codex app-server."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException

from aiteam.api.wake_push.codex_rpc import CodexRpc, OwnershipError, ReplyError, RequestError, connect
from aiteam.api.wake_push.transport import TransportResult
from aiteam.types import WakeReason, WakeStage

# Errors returned before the native input mutation. Internal and unknown errors
# can follow a committed mutation, for example when serializing the queue ACK.
_METHOD_NOT_FOUND = -32601
_INVALID_REQUEST = -32600
_DECLINED_CODES = {_INVALID_REQUEST, -32602, -32001}
_HUMAN_WAIT_FLAGS = {"waitingOnApproval", "waitingOnUserInput"}


@dataclass(frozen=True)
class _ThreadState:
    kind: str
    accepts_wake: bool
    waiting_for_user: bool = False

    @property
    def idle(self) -> bool | None:
        return {"idle": True, "active": False}.get(self.kind)


@dataclass(frozen=True)
class _Turn:
    id: str
    status: str


class HomeConflictError(OwnershipError):
    """A final ownership check failed with two known paths.

    Once queue/add succeeds this is an ownership loss during resume, and
    the existing queue receipt must survive.
    """

    def refusal(self) -> TransportResult:
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_CONFLICT, detail=str(self))


async def submit(
    socket_path: Path, thread_id: str, text: str, wake_id: str, *,
    expected_peer_pid: int, verify: Callable[[], Awaitable[bool]],
) -> TransportResult:
    """Send one wake to a verified, explicitly attached backend."""
    try:
        async with connect(socket_path, expected_peer_pid, verify) as rpc:
            await rpc.initialize()
            return await _submit(rpc, thread_id, text, wake_id)
    except HomeConflictError as conflict:
        return conflict.refusal()
    except OwnershipError:
        return TransportResult(WakeStage.SKIPPED, WakeReason.SOCKET_INVALID)
    except FileNotFoundError:
        return TransportResult(WakeStage.SKIPPED, WakeReason.SOCKET_MISSING)
    except ConnectionRefusedError:
        return TransportResult(WakeStage.FAILED, WakeReason.CONNECT_REFUSED)
    except (ReplyError, RequestError, OSError, TimeoutError, WebSocketException):
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_PROTOCOL_UNSUPPORTED)


async def resume_pending(
    socket_path: Path, thread_id: str, *,
    expected_peer_pid: int, verify: Callable[[], Awaitable[bool]],
) -> bool:
    """Start the native queue head for a still-pending, acknowledged OS wake.

    The caller must hold the OS wake group's lock and confirm its durable queue
    acknowledgement belongs to this thread. Codex selects the head atomically.
    """
    try:
        async with connect(socket_path, expected_peer_pid, verify) as rpc:
            await rpc.initialize()
            if await _interrupted_turn(rpc, thread_id) is None:
                return False
            route, _ = await _start_head(rpc, thread_id)
            return route == "resume"
    except (OwnershipError, RequestError, ReplyError, OSError, TimeoutError, WebSocketException):
        return False


async def _submit(rpc: CodexRpc, thread_id: str, text: str, wake_id: str) -> TransportResult:
    state = await _thread_state(rpc, thread_id)
    if not state.accepts_wake:
        return _unavailable(state)

    turn = await _latest_turn(rpc, thread_id)
    input_params = {
        "threadId": thread_id,
        "input": [{"type": "text", "text": text, "text_elements": []}],
        "clientUserMessageId": wake_id,
    }
    if state.idle is False:
        if turn is None or turn.status != "inProgress":
            return _unavailable(state)
        return await _steer(rpc, input_params, turn.id, waiting_for_user=state.waiting_for_user)
    if turn is not None and turn.status == "inProgress":
        return _unavailable(state)
    # App-server reports an interrupted thread as idle. Distinguish a paused
    # window from an ordinary idle queue, and resume only the former.
    paused_turn = turn if turn is not None and turn.status == "interrupted" else None
    return await _enqueue(rpc, input_params, target_idle=paused_turn is None, paused_turn=paused_turn)


def _unavailable(state: _ThreadState) -> TransportResult:
    return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_TARGET_UNAVAILABLE, target_idle=state.idle)


async def _thread_state(rpc: CodexRpc, thread_id: str) -> _ThreadState:
    # thread/read has no field selection. Use only the ID and runtime state;
    # the protocol's incidental preview and other metadata aren't consumed.
    data = await rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = data.get("thread")
    if (not isinstance(thread, dict) or thread.get("id") != thread_id
            or thread.get("turns") != [] or not isinstance(thread.get("status"), dict)):
        raise ReplyError
    status = thread["status"]
    kind = status.get("type")
    if not isinstance(kind, str):
        raise ReplyError
    if kind not in {"idle", "active"}:
        return _ThreadState(kind, accepts_wake=False)
    direct_input = thread.get("canAcceptDirectInput")
    if type(direct_input) is not bool:
        raise ReplyError
    flags = status.get("activeFlags") if kind == "active" else []
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ReplyError
    return _ThreadState(
        kind, accepts_wake=direct_input and _HUMAN_WAIT_FLAGS.issuperset(flags), waiting_for_user=bool(flags),
    )


async def _latest_turn(rpc: CodexRpc, thread_id: str) -> _Turn | None:
    try:
        result = await rpc.request("thread/turns/list", {
            "threadId": thread_id,
            "limit": 1,
            "itemsView": "notLoaded",
        })
    except RequestError as exc:
        # A new loaded thread has no materialized rollout to page yet.
        if exc.matches(
            _INVALID_REQUEST,
            f"thread {thread_id} is not materialized yet; thread/turns/list is unavailable before first user message",
        ):
            return None
        raise
    turns = result.get("data")
    if turns == []:
        return None
    if not isinstance(turns, list) or len(turns) != 1 or not isinstance(turns[0], dict):
        raise ReplyError
    turn = turns[0]
    turn_id, status = turn.get("id"), turn.get("status")
    if (turn.get("itemsView") != "notLoaded" or turn.get("items") != []
            or not isinstance(turn_id, str) or not turn_id
            or status not in ("inProgress", "interrupted", "completed", "failed")):
        raise ReplyError
    return _Turn(turn_id, status)


async def _steer(
    rpc: CodexRpc, params: dict[str, Any], expected_turn_id: str, *, waiting_for_user: bool,
) -> TransportResult:
    try:
        result = await rpc.request("turn/steer", {**params, "expectedTurnId": expected_turn_id})
        if result.get("turnId") != expected_turn_id:
            raise ReplyError
    except (RequestError, ReplyError) as exc:
        if not waiting_for_user:
            return _write_failure(exc, target_idle=False)
        if _steer_rejected_before_submission(exc, expected_turn_id):
            return await _enqueue(rpc, params, target_idle=False)
        return _uncertain_write(target_idle=False)
    return TransportResult(WakeStage.WRITTEN, target_idle=False, codex_route="steer")


def _steer_rejected_before_submission(error: RequestError | ReplyError, expected_turn_id: str) -> bool:
    if not isinstance(error, RequestError):
        return False
    # Codex 0.177.3 maps these NotSubmitted reasons to invalid_request before
    # inserting pending input. Other errors with the same code are ambiguous.
    if any(error.matches(_INVALID_REQUEST, message) for message in (
        "no active turn to steer", "cannot steer a review turn", "cannot steer a compact turn",
    )):
        return True
    expected = re.escape(expected_turn_id)
    mismatch = re.compile(rf"expected active turn id `{expected}` but found `(?!{expected}`)[^`\s]+`")
    return error.matches(_INVALID_REQUEST, mismatch)


async def _enqueue(
    rpc: CodexRpc, params: dict[str, Any], *, target_idle: bool, paused_turn: _Turn | None = None,
) -> TransportResult:
    try:
        data = await rpc.request("thread/queue/add", params)
        queued = data.get("queuedSubmission")
        if not isinstance(queued, dict) or queued.get("clientUserMessageId") != params["clientUserMessageId"]:
            raise ReplyError
        queue_item_id = queued.get("id")
        if not isinstance(queue_item_id, str) or str(uuid.UUID(queue_item_id)) != queue_item_id:
            raise ReplyError
    except (RequestError, ReplyError, ValueError) as exc:
        return _write_failure(exc, target_idle=target_idle)
    if paused_turn is not None:
        return await _resume(rpc, params["threadId"], paused_turn, queue_item_id)
    return TransportResult(WakeStage.WRITTEN, target_idle=target_idle, queue_item_id=queue_item_id, codex_route="queue")


async def _resume(rpc: CodexRpc, thread_id: str, paused_turn: _Turn, queue_item_id: str) -> TransportResult:
    route = "queue_only"
    reason = ""
    try:
        still_paused = await _interrupted_turn(rpc, thread_id) == paused_turn
    except OwnershipError:
        reason = WakeReason.SOCKET_INVALID
    except (RequestError, ReplyError):
        reason = WakeReason.CODEX_PROTOCOL_UNSUPPORTED
    else:
        if still_paused:
            route, reason = await _start_head(rpc, thread_id)
    return TransportResult(
        WakeStage.WRITTEN, reason, target_idle=False, queue_item_id=queue_item_id, codex_route=route,
    )


async def _interrupted_turn(rpc: CodexRpc, thread_id: str) -> _Turn | None:
    state = await _thread_state(rpc, thread_id)
    if not state.idle or not state.accepts_wake:
        return None
    turn = await _latest_turn(rpc, thread_id)
    return turn if turn is not None and turn.status == "interrupted" else None


async def _start_head(rpc: CodexRpc, thread_id: str) -> tuple[str, str]:
    # Without queuedSubmissionId, the native operation selects the head
    # under its dispatch lock and starts it only while the thread is idle.
    try:
        data = await rpc.request("thread/queue/start", {"threadId": thread_id})
    except OwnershipError:
        return "queue_only", WakeReason.SOCKET_INVALID
    except (RequestError, ReplyError) as exc:
        return "queue_only", _decline_reason(exc) or WakeReason.CODEX_QUEUE_START_UNCERTAIN
    turn = data.get("turn")
    if isinstance(turn, dict) and turn.get("status") == "inProgress" and isinstance(turn.get("id"), str) and turn["id"]:
        return "resume", ""
    return "queue_only", WakeReason.CODEX_QUEUE_START_UNCERTAIN


def _decline_reason(error: RequestError | ReplyError | ValueError) -> WakeReason | None:
    if isinstance(error, RequestError):
        if error.code == _METHOD_NOT_FOUND:
            return WakeReason.CODEX_PROTOCOL_UNSUPPORTED
        if error.code in _DECLINED_CODES:
            return WakeReason.CODEX_WRITE_REJECTED
    return None


def _write_failure(error: RequestError | ReplyError | ValueError, *, target_idle: bool) -> TransportResult:
    reason = _decline_reason(error)
    if reason is WakeReason.CODEX_PROTOCOL_UNSUPPORTED:
        return TransportResult(WakeStage.SKIPPED, reason, target_idle=target_idle)
    if reason is not None:
        return TransportResult(WakeStage.FAILED, reason, target_idle=target_idle)
    return _uncertain_write(target_idle=target_idle)


def _uncertain_write(*, target_idle: bool) -> TransportResult:
    return TransportResult(WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN, target_idle=target_idle)
