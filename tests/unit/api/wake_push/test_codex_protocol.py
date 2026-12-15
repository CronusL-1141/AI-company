"""Codex wake delivery through a temporary app-server WebSocket endpoint."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import unix_serve

from aiteam import __version__
from aiteam.api.wake_push import codex_protocol
from aiteam.types import WakeReason, WakeStage

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="Unix peer credentials required",
)]

THREAD = "01900000-0000-7000-8000-000000000001"
TURN = "01900000-0000-7000-8000-000000000002"
QUEUE_ITEM = "01900000-0000-7000-8000-000000000003"
WAKE = "01900000-0000-7000-8000-000000000004"
TEXT = "有人点名"
INPUT = [{"type": "text", "text": TEXT, "text_elements": []}]
ACTIVE = {"type": "active", "activeFlags": []}
IDLE = {"type": "idle"}
DROP_ACK = object()


@dataclass(frozen=True)
class RpcError:
    code: int
    message: str
    data: dict | None = None


@asynccontextmanager
async def app_server(*steps, notification_count=None):
    """Serve the app-server's wire shapes with a strict ordered request script."""
    notification_count = notification_count or {}
    received = []
    steps = iter((
        ("initialize", {
            "clientInfo": {"name": "aiteam_wake", "version": __version__},
            "capabilities": {"experimentalApi": True},
        }, {"userAgent": "codex/0.177.3", "codexHome": "/tmp/isolated",
            "platformFamily": "unix", "platformOs": sys.platform}),
        ("initialized", None, None),
        *steps,
    ))

    async def handler(connection):
        async for frame in connection:
            message = json.loads(frame)
            received.append(message["method"])
            method, params, response = next(steps)
            assert message["method"] == method
            assert message.get("params") == params
            if response is DROP_ACK:
                await connection.close()
                return
            if response is None:
                continue
            # The real server may interleave notifications with RPC replies.
            for _ in range(notification_count.get(method, 1)):
                await connection.send(json.dumps({
                    "method": "thread/status/changed",
                    "params": {"threadId": THREAD, "status": IDLE},
                }))
            reply = {"id": message["id"]}
            if isinstance(response, RpcError):
                reply["error"] = {"code": response.code, "message": response.message}
                if response.data is not None:
                    reply["error"]["data"] = response.data
            else:
                reply["result"] = response
            await connection.send(json.dumps(reply))

    # Keep the Unix socket path shorter than macOS's sockaddr_un limit.
    with tempfile.TemporaryDirectory(prefix="os-wake-", dir="/tmp") as folder:
        socket_path = Path(folder) / "app.sock"
        async with unix_serve(handler, path=str(socket_path)):
            yield socket_path, received


def read(status, **fields):
    return ("thread/read", {"threadId": THREAD, "includeTurns": False}, {
        "thread": {"id": THREAD, "canAcceptDirectInput": True, "status": status,
                   "turns": [], **fields},
        "readState": None,
    })


def turns_reply(response):
    return ("thread/turns/list", {
        "threadId": THREAD, "limit": 1, "itemsView": "notLoaded",
    }, response)


def latest(status, *, turn_id=TURN):
    data = [] if status is None else [{
        "id": turn_id, "status": status, "items": [], "itemsView": "notLoaded",
        "rootTurnId": turn_id, "clientTurnId": None, "error": None, "startedAt": None,
        "completedAt": None, "durationMs": None, "metadata": None,
    }]
    return turns_reply({"data": data, "nextCursor": None, "backwardsCursor": None})


def unmaterialized():
    return turns_reply(RpcError(
        -32600, f"thread {THREAD} is not materialized yet; thread/turns/list is unavailable before first user message",
    ))


def steer(reply):
    return ("turn/steer", {
        "threadId": THREAD, "clientUserMessageId": WAKE, "input": INPUT, "expectedTurnId": TURN,
    }, reply)


def add():
    return ("thread/queue/add", {
        "threadId": THREAD, "input": INPUT, "clientUserMessageId": WAKE,
    }, {"queuedSubmission": {
        "id": QUEUE_ITEM, "input": INPUT, "clientUserMessageId": WAKE,
        "responsesapiClientMetadata": None,
    }})


async def yes():
    return True


async def submit(socket_path, verify=yes):
    return await codex_protocol.submit(socket_path, THREAD, TEXT, WAKE, expected_peer_pid=os.getpid(), verify=verify)


async def test_idle_enqueues_once_through_app_server():
    # Given the registered backend has an idle thread.
    async with app_server(read({"type": "idle"}), latest("completed"), add()) as (path, calls):
        # When the OS submits a wake.
        result = await submit(path)
    # Then the server's own queue acknowledgement determines the result.
    assert (result.stage, result.codex_route, result.queue_item_id, result.target_idle) == (
        WakeStage.WRITTEN, "queue", QUEUE_ITEM, True,
    )
    assert calls == ["initialize", "initialized", "thread/read", "thread/turns/list", "thread/queue/add"]


@pytest.mark.parametrize("after_add", [False, True], ids=["before-add", "already-queued"])
async def test_conflicting_homes_stop_the_next_write_without_losing_a_queue_ack(after_add):
    steps = (read(IDLE), latest("interrupted"), add()) if after_add else ()
    async with app_server(*steps) as (path, calls):
        async def verify():
            if not after_add or "thread/queue/add" in calls:
                raise codex_protocol.HomeConflictError("writer '/current', hook '/reported'")
            return True

        result = await submit(path, verify=verify)
    if after_add:
        assert (result.stage, result.queue_item_id, result.codex_route) == (WakeStage.WRITTEN, QUEUE_ITEM, "queue_only")
        assert calls[-1] == "thread/queue/add"
    else:
        assert not calls
        assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.CODEX_HOME_CONFLICT)
        assert "/current" in result.detail and "/reported" in result.detail


async def test_socket_peer_must_be_the_registered_backend():
    # Given the socket actually belongs to another process than the registered listener.
    async with app_server() as (path, calls):
        # When the OS attempts to submit a wake.
        result = await codex_protocol.submit(path, THREAD, TEXT, WAKE, expected_peer_pid=os.getpid() + 1, verify=yes)
    # Then the client sends no protocol frames to the listener.
    assert calls == []
    assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.SOCKET_INVALID)


async def test_new_idle_thread_can_receive_its_first_queued_message():
    async with app_server(read(IDLE), unmaterialized(), add()) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.codex_route, result.queue_item_id) == (WakeStage.WRITTEN, "queue", QUEUE_ITEM)
    assert calls[-1] == "thread/queue/add"


async def test_appends_to_active_turn_only_without_interrupting_or_queueing():
    async with app_server(read(ACTIVE), latest("inProgress"), steer({"turnId": TURN})) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.codex_route, result.queue_item_id, result.target_idle) == (
        WakeStage.WRITTEN, "steer", None, False,
    )
    assert calls == ["initialize", "initialized", "thread/read", "thread/turns/list", "turn/steer"]


@pytest.mark.parametrize("flag", ["waitingOnApproval", "waitingOnUserInput"])
async def test_active_turn_waiting_for_person_steers_once_when_accepted(flag):
    # Given the active turn is waiting on a person's approval or input.
    async with app_server(
        read({**ACTIVE, "activeFlags": [flag]}), latest("inProgress"), steer({"turnId": TURN}),
    ) as (path, calls):
        # When Codex accepts the OS wake for that turn.
        result = await submit(path)
    # Then the successful steer is the only write.
    assert (result.stage, result.codex_route, result.queue_item_id, result.target_idle) == (
        WakeStage.WRITTEN, "steer", None, False,
    )
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer"]


@pytest.mark.parametrize("flag", ["waitingOnApproval", "waitingOnUserInput"])
@pytest.mark.parametrize("rejection", [
    RpcError(-32600, "no active turn to steer"),
    RpcError(-32600, f"expected active turn id `{TURN}` but found `{WAKE}`"),
    RpcError(-32600, "cannot steer a review turn", {
        "message": "cannot steer a review turn", "misalignment": None, "additionalDetails": None,
        "codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "review"}},
    }),
    RpcError(-32600, "cannot steer a compact turn", {
        "message": "cannot steer a compact turn", "misalignment": None, "additionalDetails": None,
        "codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}},
    }),
], ids=["no-active-turn", "different-active-turn", "review-turn", "compact-turn"])
async def test_waiting_turn_queues_once_after_explicit_steer_rejection(flag, rejection):
    # Given the active turn was waiting and Codex rejects the steer before accepting it.
    async with app_server(
        read({**ACTIVE, "activeFlags": [flag]}), latest("inProgress"), steer(rejection), add(),
    ) as (path, calls):
        # When the OS submits the wake.
        result = await submit(path)
    # Then the original payload goes into the native queue once and the ack identifies it.
    assert (result.stage, result.reason, result.codex_route, result.queue_item_id, result.target_idle) == (
        WakeStage.WRITTEN, "", "queue", QUEUE_ITEM, False,
    )
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer", "thread/queue/add"]


@pytest.mark.parametrize("reply", [
    DROP_ACK,
    {"turnId": WAKE},
    RpcError(-32603, "unexpected backend failure"),
    RpcError(-32600, "cannot report whether the input was accepted"),
    RpcError(-32600, f"expected active turn id `{WAKE}` but found `{TURN}`"),
    RpcError(-32600, f"expected active turn id `{TURN}` but found `{TURN}`"),
    RpcError(-32603, "no active turn to steer"),
], ids=["lost-ack", "wrong-turn-ack", "internal-error", "unknown-invalid-request", "different-request", "same-turn",
        "wrong-code"])
async def test_waiting_turn_does_not_queue_after_uncertain_steer(reply):
    async with app_server(
        read({**ACTIVE, "activeFlags": ["waitingOnApproval"]}), latest("inProgress"), steer(reply),
    ) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason, result.queue_item_id, result.target_idle) == (
        WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN, None, False,
    )
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer"]


async def test_waiting_turn_does_not_queue_after_steer_timeout(monkeypatch):
    receive = ClientConnection.recv
    waiting = read({**ACTIVE, "activeFlags": ["waitingOnUserInput"]})
    async with app_server(waiting, latest("inProgress"), steer({"turnId": TURN})) as (path, calls):
        async def timeout_waiting_for_ack(connection, *args, **kwargs):
            frame = await receive(connection, *args, **kwargs)
            if calls[-1] == "turn/steer":
                raise TimeoutError
            return frame

        monkeypatch.setattr(ClientConnection, "recv", timeout_waiting_for_ack)
        result = await submit(path)
    assert (result.stage, result.reason, result.queue_item_id) == (
        WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN, None,
    )
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer"]


async def test_waiting_turn_does_not_resend_queue_add_without_ack():
    method, params, _ = add()
    async with app_server(
        read({**ACTIVE, "activeFlags": ["waitingOnApproval"]}), latest("inProgress"),
        steer(RpcError(-32600, "no active turn to steer")), (method, params, DROP_ACK),
    ) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason, result.queue_item_id, result.target_idle) == (
        WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN, None, False,
    )
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer", "thread/queue/add"]


async def test_regular_active_turn_does_not_queue_after_steer_rejection():
    rejection = steer(RpcError(-32600, "no active turn to steer"))
    async with app_server(read(ACTIVE), latest("inProgress"), rejection) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason) == (WakeStage.FAILED, WakeReason.CODEX_WRITE_REJECTED)
    assert calls[2:] == ["thread/read", "thread/turns/list", "turn/steer"]


@pytest.mark.parametrize("state", [
    read({**ACTIVE, "activeFlags": ["futureFlag"]}),
    read({**ACTIVE, "activeFlags": ["waitingOnApproval"]}, canAcceptDirectInput=False),
], ids=["unknown-flag", "input-blocked"])
async def test_waiting_wake_still_requires_supported_state_and_direct_input(state):
    async with app_server(state) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.CODEX_TARGET_UNAVAILABLE)
    assert calls[2:] == ["thread/read"]


def start_head(response):
    return ("thread/queue/start", {"threadId": THREAD}, response)


def start_ack():
    return {"turn": {
        "id": "01900000-0000-7000-8000-000000000005", "status": "inProgress",
        "items": [], "itemsView": "notLoaded", "clientTurnId": None,
        "error": None, "startedAt": None, "completedAt": None, "durationMs": None,
    }}


async def resume_pending(socket_path, verify=yes):
    return await codex_protocol.resume_pending(socket_path, THREAD, expected_peer_pid=os.getpid(), verify=verify)


@pytest.mark.parametrize(("reply", "accepted"), [
    (start_ack(), True),
    (DROP_ACK, False),
    ({"turn": {"id": "", "status": "inProgress"}}, False),
    (RpcError(-32600, "thread already has an active or pending turn"), False),
], ids=["accepted", "lost-ack", "invalid-ack", "became-active"])
async def test_coalesced_wake_only_attempts_to_resume_native_head(reply, accepted):
    # Given the entry has a durable OS queue acknowledgement and the thread is interrupted.
    async with app_server(read(IDLE), latest("interrupted"), start_head(reply)) as (path, calls):
        # When a later mention coalesces into that group.
        result = await resume_pending(path)
    # Then Codex chooses its original queue head and the result requires its acknowledgement.
    assert calls == ["initialize", "initialized", "thread/read", "thread/turns/list", "thread/queue/start"]
    assert result is accepted


@pytest.mark.parametrize("steps", [
    (read(ACTIVE),),
    (read({"type": "notLoaded"}, canAcceptDirectInput=None),),
    (read(IDLE, canAcceptDirectInput=False),),
    (read(IDLE), latest("completed")),
    (read(IDLE), latest("inProgress")),
    (read(IDLE), latest(None)),
    (read(IDLE), unmaterialized()),
    (read(IDLE), turns_reply(DROP_ACK)),
], ids=[
    "active", "unloaded", "input-blocked", "completed", "pending-turn", "empty", "unmaterialized", "status-unknown",
])
async def test_coalesced_wake_cannot_start_outside_confirmed_interrupted_state(steps):
    async with app_server(*steps, start_head(start_ack())) as (path, calls):
        result = await resume_pending(path)
    assert calls == ["initialize", "initialized", *(method for method, _, _ in steps)]
    assert result is False


async def test_coalesced_wake_rechecks_ownership_before_starting_head():
    async with app_server(read(IDLE), latest("interrupted"), start_head(start_ack())) as (path, calls):
        async def still_owned():
            return "thread/turns/list" not in calls

        result = await resume_pending(path, verify=still_owned)
    assert calls == ["initialize", "initialized", "thread/read", "thread/turns/list"]
    assert result is False


@pytest.mark.parametrize(("reply", "route", "reason"), [
    (start_ack(), "resume", ""),
    (DROP_ACK, "queue_only", WakeReason.CODEX_QUEUE_START_UNCERTAIN),
    (RpcError(-32600, "thread already has an active or pending turn"), "queue_only", WakeReason.CODEX_WRITE_REJECTED),
], ids=["resumed", "lost-ack", "idle-precondition-failed"])
async def test_interrupted_thread_starts_native_head_after_durable_add(reply, route, reason):
    async with app_server(
        read(IDLE), latest("interrupted"), add(), read(IDLE), latest("interrupted"), start_head(reply),
    ) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason, result.queue_item_id, result.codex_route, result.target_idle) == (
        WakeStage.WRITTEN, reason, QUEUE_ITEM, route, False,
    )
    assert calls[2:] == [
        "thread/read", "thread/turns/list", "thread/queue/add",
        "thread/read", "thread/turns/list", "thread/queue/start",
    ]


async def test_ownership_revocation_after_add_preserves_the_confirmed_queue_item():
    async with app_server(read(IDLE), latest("interrupted"), add()) as (path, calls):
        async def still_owned():
            return "thread/queue/add" not in calls

        result = await submit(path, verify=still_owned)
    assert (result.stage, result.reason, result.queue_item_id, result.codex_route, result.target_idle) == (
        WakeStage.WRITTEN, WakeReason.SOCKET_INVALID, QUEUE_ITEM, "queue_only", False,
    )
    assert calls[-1] == "thread/queue/add"


async def test_turn_becoming_active_after_add_leaves_confirmed_item_queued():
    async with app_server(read(IDLE), latest("interrupted"), add(), read(ACTIVE)) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.queue_item_id, result.codex_route) == (WakeStage.WRITTEN, QUEUE_ITEM, "queue_only")
    assert calls[-1] == "thread/read"


async def test_changed_interrupted_turn_cannot_authorize_the_old_resume():
    async with app_server(
        read(IDLE), latest("interrupted"), add(), read(IDLE), latest("interrupted", turn_id=WAKE),
    ) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.queue_item_id, result.codex_route) == (WakeStage.WRITTEN, QUEUE_ITEM, "queue_only")
    assert calls[-1] == "thread/turns/list"


async def test_owner_is_rechecked_before_queue_write():
    async with app_server(read(IDLE), latest("completed"), add()) as (path, calls):
        async def still_owned():
            return "thread/turns/list" not in calls

        result = await submit(path, verify=still_owned)
    assert calls[-1] == "thread/turns/list"
    assert (result.stage, result.reason, result.queue_item_id) == (
        WakeStage.SKIPPED, WakeReason.SOCKET_INVALID, None,
    )


@pytest.mark.parametrize(("reply", "stage", "reason"), [
    (DROP_ACK, WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN),
    (RpcError(-32603, "unexpected backend failure"), WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN),
    ({"queuedSubmission": {"id": QUEUE_ITEM, "clientUserMessageId": TURN, "input": INPUT}},
     WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN),
    ({"queuedSubmission": {"id": "not-a-queue-uuid", "clientUserMessageId": WAKE, "input": INPUT}},
     WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN),
    (RpcError(-32600, "validation rejected"), WakeStage.FAILED, WakeReason.CODEX_WRITE_REJECTED),
    (RpcError(-32601, "method not found"), WakeStage.SKIPPED, WakeReason.CODEX_PROTOCOL_UNSUPPORTED),
], ids=["lost-ack", "internal-error", "wrong-ack", "invalid-queue-id", "explicit-rejection", "unsupported-method"])
async def test_queue_write_reports_uncertainty_or_rejection_without_resending(reply, stage, reason):
    method, params, _ = add()
    async with app_server(read(IDLE), latest("completed"), (method, params, reply)) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason, result.queue_item_id) == (stage, reason, None)
    assert calls[-1] == "thread/queue/add"
    assert calls.count("thread/queue/add") == 1


async def test_foreign_thread_metadata_cannot_authorize_queue_write():
    async with app_server(read(IDLE, id=TURN)) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.CODEX_PROTOCOL_UNSUPPORTED)
    assert calls == ["initialize", "initialized", "thread/read"]


async def test_notification_flood_after_queue_write_keeps_outcome_uncertain():
    async with app_server(
        read(IDLE), latest("completed"), add(), notification_count={"thread/queue/add": 64},
    ) as (path, calls):
        result = await submit(path)
    assert (result.stage, result.reason) == (WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN)
    assert calls.count("thread/queue/add") == 1


async def test_wire_logging_does_not_capture_wake_or_preview(caplog):
    with caplog.at_level(logging.DEBUG, logger="websockets.client"):
        async with app_server(read(IDLE, preview="private thread text"), latest("completed"), add()) as (path, _):
            result = await submit(path)
    assert result.stage is WakeStage.WRITTEN
    assert all(record.name != "websockets.client" for record in caplog.records)
