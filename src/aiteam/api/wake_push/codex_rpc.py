"""The app-server JSON-RPC session over an ownership-checked Unix socket."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import struct
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from re import Pattern
from typing import Any

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import WebSocketException

from aiteam import __version__

SESSION_TIMEOUT_SECONDS = 15
_MAX_REPLY_FRAMES = 64
# Darwin's sys/un.h socket option; macOS Python doesn't expose LOCAL_PEERPID.
_DARWIN_LOCAL_PEERPID = 0x002
_DARWIN_SOL_LOCAL = 0
# The default WebSocket logger includes complete frame payloads at DEBUG.
_WIRE_LOGGER = logging.Logger(__name__ + ".wire", level=logging.CRITICAL + 1)


class OwnershipError(Exception):
    """The registered owner of the socket can no longer be confirmed."""


class ReplyError(Exception):
    """The app-server did not return a usable acknowledgement."""


class RequestError(Exception):
    """A structured app-server error. Its text and data can contain private inputs."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self._message = message
        super().__init__(code)

    def matches(self, code: int, message: str | Pattern[str]) -> bool:
        if self.code != code:
            return False
        if isinstance(message, str):
            return self._message == message
        return message.fullmatch(self._message) is not None


async def _require_owner(verify: Callable[[], Awaitable[bool]], deadline: float) -> None:
    try:
        async with asyncio.timeout_at(deadline):
            if await verify():
                return
    except TimeoutError as exc:
        raise OwnershipError from exc
    raise OwnershipError


def _is_owned_peer(peer: socket.socket, expected_pid: int) -> bool:
    if sys.platform == "darwin":
        pid = peer.getsockopt(_DARWIN_SOL_LOCAL, _DARWIN_LOCAL_PEERPID)
        # sys/ucred.h defines the prefix of Darwin's xucred as version, then effective UID.
        credentials = peer.getsockopt(_DARWIN_SOL_LOCAL, socket.LOCAL_PEERCRED, 256)
        _, uid = struct.unpack_from("=II", credentials)
    elif sys.platform == "linux":
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("=iII"))
        pid, uid, _ = struct.unpack("=iII", credentials)
    else:
        return False
    return pid == expected_pid and uid == os.geteuid()


@asynccontextmanager
async def connect(
    path: Path, expected_peer_pid: int, verify: Callable[[], Awaitable[bool]],
) -> AsyncIterator[CodexRpc]:
    deadline = asyncio.get_running_loop().time() + SESSION_TIMEOUT_SECONDS
    await _require_owner(verify, deadline)
    if sys.platform not in {"darwin", "linux"} or expected_peer_pid <= 0 or not path.is_absolute():
        raise OwnershipError
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.setblocking(False)
        async with asyncio.timeout_at(deadline):
            await asyncio.get_running_loop().sock_connect(peer, str(path))
        if not _is_owned_peer(peer, expected_peer_pid):
            raise OwnershipError
        await _require_owner(verify, deadline)
        # Hand the connected and authenticated socket to websockets. No path is reopened.
        async with unix_connect(
            sock=peer,
            open_timeout=max(0, deadline - asyncio.get_running_loop().time()),
            close_timeout=1,
            compression=None,
            ping_interval=None,
            logger=_WIRE_LOGGER,
        ) as websocket:
            yield CodexRpc(websocket, verify, deadline)


class CodexRpc:
    """One outstanding request at a time, indexed by the connection's request ID."""

    def __init__(
        self, websocket: ClientConnection, verify: Callable[[], Awaitable[bool]], deadline: float,
    ) -> None:
        self._websocket = websocket
        self._verify = verify
        self._deadline = deadline
        self._request_id = 0

    async def initialize(self) -> None:
        result = await self.request("initialize", {
            "clientInfo": {"name": "aiteam_wake", "version": __version__},
            "capabilities": {"experimentalApi": True},
        })
        if (result.get("platformFamily") != "unix"
                or not isinstance(result.get("userAgent"), str)
                or not isinstance(result.get("codexHome"), str)):
            raise ReplyError
        await self._send('{"method":"initialized"}')

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        frame = json.dumps({"id": request_id, "method": method, "params": params})
        await self._send(frame)
        try:
            async with asyncio.timeout_at(self._deadline):
                return await self._response(request_id)
        except (OSError, TimeoutError, ValueError, WebSocketException) as exc:
            raise ReplyError from exc

    async def _send(self, frame: str) -> None:
        await _require_owner(self._verify, self._deadline)
        try:
            async with asyncio.timeout_at(self._deadline):
                await self._websocket.send(frame)
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise ReplyError from exc

    async def _response(self, request_id: int) -> dict[str, Any]:
        for _ in range(_MAX_REPLY_FRAMES):
            message = json.loads(await self._websocket.recv())
            if not isinstance(message, dict):
                raise ReplyError
            if isinstance(message.get("method"), str):
                # Notifications and server requests do not acknowledge this write.
                continue
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise ReplyError
            result = message.get("result")
            error = message.get("error")
            if "error" not in message and isinstance(result, dict):
                return result
            if ("result" not in message and isinstance(error, dict)
                    and type(error.get("code")) is int and isinstance(error.get("message"), str)):
                raise RequestError(error["code"], error["message"])
            raise ReplyError
        raise ReplyError
