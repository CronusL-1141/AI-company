"""Withdraw confirmed pending inputs through a short-lived Codex app-server."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from aiteam import __version__
from aiteam.api.wake_push.codex_native_queue import is_queue_id

_WITHDRAW_TIMEOUT_SECONDS = 3
_REAP_TIMEOUT_SECONDS = 1
_MAX_QUEUE_ITEMS = 100
_MAX_FRAME_BYTES = 256 * 1024
_MAX_REPLY_FRAMES = 32


class _ProtocolError(Exception):
    """No usable confirmation. Protocol payloads are never included."""


class _StdioRpc:
    def __init__(self, stdin: asyncio.StreamWriter, stdout: asyncio.StreamReader) -> None:
        self._stdin = stdin
        self._stdout = stdout
        self._request_id = 0

    async def send(self, message: dict[str, Any]) -> None:
        self._stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        await self._stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._request_id += 1
        await self.send({"id": self._request_id, "method": method, "params": params})
        for _ in range(_MAX_REPLY_FRAMES):
            line = await self._stdout.readline()
            if not line.endswith(b"\n") or len(line) > _MAX_FRAME_BYTES:
                raise _ProtocolError
            reply = json.loads(line)
            if not isinstance(reply, dict):
                raise _ProtocolError
            if isinstance(reply.get("method"), str) and "id" not in reply:
                continue
            if (type(reply.get("id")) is not int or reply["id"] != self._request_id
                    or "error" in reply or not isinstance(reply.get("result"), dict)):
                raise _ProtocolError
            return reply["result"]
        raise _ProtocolError


@asynccontextmanager
async def _app_server(binary: Path, env: dict[str, str]) -> AsyncIterator[_StdioRpc]:
    # Own the read pipe so aborting a saturated or malformed exchange can close
    # it immediately. Child cleanup never reads unbounded stdout or stderr.
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as output, os.fdopen(write_fd, "wb") as child_output:
        stdout = asyncio.StreamReader(limit=_MAX_FRAME_BYTES)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stdout), output,
        )
        try:
            child = await asyncio.create_subprocess_exec(
                str(binary), "app-server", "--stdio", "-c", "analytics.enabled=false",
                cwd=env["HOME"], env=env, stdin=asyncio.subprocess.PIPE,
                stdout=child_output, stderr=asyncio.subprocess.DEVNULL,
            )
            child_output.close()
            assert child.stdin is not None
            try:
                yield _StdioRpc(child.stdin, stdout)
            finally:
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.kill()
                child.stdin.transport.abort()
                with suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(child.wait()), _REAP_TIMEOUT_SECONDS)
        finally:
            transport.close()


async def _queue_items(client: _StdioRpc, thread_id: str) -> dict[str, dict[str, Any]]:
    page = await client.request("thread/queue/list", {"threadId": thread_id, "limit": _MAX_QUEUE_ITEMS})
    data = page.get("data")
    if ("nextCursor" not in page or page["nextCursor"] is not None
            or not isinstance(data, list) or len(data) > _MAX_QUEUE_ITEMS):
        raise _ProtocolError
    items: dict[str, dict[str, Any]] = {}
    for item in data:
        if not isinstance(item, dict) or not is_queue_id(item.get("id")) or item["id"] in items:
            raise _ProtocolError
        items[item["id"]] = item
    return items


def _matches(item: dict[str, Any], templates: frozenset[str]) -> bool:
    if (not is_queue_id(item.get("clientUserMessageId"))
            or "responsesapiClientMetadata" not in item or item["responsesapiClientMetadata"] is not None):
        return False
    inputs = item.get("input")
    if not isinstance(inputs, list) or len(inputs) != 1 or not isinstance(inputs[0], dict):
        return False
    text = inputs[0].get("text")
    return isinstance(text, str) and text in templates and inputs[0] == {
        "type": "text", "text": text, "text_elements": [],
    }


async def withdraw(
    binary: Path, env: dict[str, str], thread_id: str, expected: dict[str, frozenset[str]], *,
    claim: Callable[[str], Awaitable[bool]],
) -> set[str]:
    """Return queue IDs with a confirmed deletion. Failure can leave a partial result."""
    deleted: set[str] = set()
    if (os.name != "posix" or not expected or len(expected) > _MAX_QUEUE_ITEMS or not binary.is_absolute()
            or not is_queue_id(thread_id)
            or not all(Path(env.get(name, "")).is_absolute() for name in ("HOME", "CODEX_HOME"))):
        return deleted
    # Only confirmed replies enter deleted. A lost reply never triggers a retry.
    try:
        async with asyncio.timeout(_WITHDRAW_TIMEOUT_SECONDS), _app_server(binary, env) as client:
            initialized = await client.request("initialize", {
                "clientInfo": {"name": "aiteam_wake_withdraw", "version": __version__},
                "capabilities": {"experimentalApi": True},
            })
            if (initialized.get("codexHome") != env["CODEX_HOME"] or initialized.get("platformFamily") != "unix"
                    or not isinstance(initialized.get("userAgent"), str)):
                return deleted
            await client.send({"method": "initialized"})
            items = await _queue_items(client, thread_id)
            for item_id, original in items.items():
                templates = expected.get(item_id)
                if not templates or not _matches(original, templates):
                    continue
                try:
                    claimed = await claim(item_id)
                except Exception:
                    # Claim failures must not result in a delete or affect ACK.
                    return deleted
                if claimed is not True:
                    continue
                current = (await _queue_items(client, thread_id)).get(item_id)
                # Abort if an edit or removal occurred during claim. Codex has
                # no compare-and-delete RPC for the interval after this read.
                if current != original:
                    continue
                result = await client.request(
                    "thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": item_id},
                )
                if result.get("deleted") is True:
                    deleted.add(item_id)
                elif result.get("deleted") is not False:
                    raise _ProtocolError
    except (_ProtocolError, OSError, TimeoutError, ValueError, RecursionError):
        pass
    return deleted
