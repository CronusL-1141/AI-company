"""Withdraw confirmed pending inputs through a short-lived Codex app-server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from aiteam import __version__
from aiteam.api.wake_push.codex_native_queue import is_queue_id

logger = logging.getLogger(__name__)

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


def _mismatch(item: dict[str, Any], templates: frozenset[str]) -> str | None:
    """Only return fixed diagnostics. Neither queue data nor RPC errors belong in logs."""
    if "responsesapiClientMetadata" not in item:
        return "missing_responsesapiClientMetadata"
    if item["responsesapiClientMetadata"] is not None or not is_queue_id(item.get("clientUserMessageId")):
        return "unverified_metadata"
    inputs = item.get("input")
    if not isinstance(inputs, list) or len(inputs) != 1 or not isinstance(inputs[0], dict):
        return "input_shape"
    text = inputs[0].get("text")
    if not isinstance(text, str) or text not in templates:
        return "template_changed"
    if inputs[0] != {"type": "text", "text": text, "text_elements": []}:
        return "input_shape"
    return None


async def withdraw(
    binary: Path, env: dict[str, str], thread_id: str, expected: dict[str, frozenset[str]], *,
    claim: Callable[[str], Awaitable[bool]],
    on_absent: Callable[[str], Awaitable[bool]] | None = None,
) -> set[str]:
    """Report absences from a complete list separately. Return only confirmed deletions."""
    deleted: set[str] = set()
    if not expected:
        return deleted
    if (os.name != "posix" or len(expected) > _MAX_QUEUE_ITEMS or not binary.is_absolute()
            or not is_queue_id(thread_id)
            or not all(Path(env.get(name, "")).is_absolute() for name in ("HOME", "CODEX_HOME"))):
        logger.warning("Codex wake withdrawal stopped stage=preflight candidates=%d", len(expected))
        return deleted
    failures: set[str] = set()
    stage = "launch"
    # Only confirmed replies enter deleted. A lost reply never triggers a retry.
    try:
        async with asyncio.timeout(_WITHDRAW_TIMEOUT_SECONDS), _app_server(binary, env) as client:
            stage = "initialize"
            initialized = await client.request("initialize", {
                "clientInfo": {"name": "aiteam_wake_withdraw", "version": __version__},
                "capabilities": {"experimentalApi": True},
            })
            if (initialized.get("codexHome") != env["CODEX_HOME"] or initialized.get("platformFamily") != "unix"
                    or not isinstance(initialized.get("userAgent"), str)):
                raise _ProtocolError
            await client.send({"method": "initialized"})
            stage = "list"
            items = await _queue_items(client, thread_id)
            for item_id, templates in expected.items():
                original = items.get(item_id)
                if original is not None and (problem := _mismatch(original, templates)):
                    failures.add(f"stage=match reason={problem}")
                    continue
                stage = "absent" if original is None else "claim"
                close_group = on_absent if original is None else claim
                if close_group is None:
                    failures.add("stage=match reason=not_listed")
                    continue
                try:
                    closed = await close_group(item_id)
                except Exception:
                    failures.add(f"stage={stage} reason=error")
                    break
                if closed is not True:
                    failures.add(f"stage={stage} reason=refused")
                    continue
                # A missing input may be on its way to the hook. It was
                # never deleted by this exchange.
                if original is None:
                    continue
                stage = "recheck"
                current = (await _queue_items(client, thread_id)).get(item_id)
                # Abort if an edit or removal occurred during claim. Codex has
                # no compare-and-delete RPC for the interval after this read.
                if current != original:
                    failures.add("stage=recheck reason=changed")
                    continue
                stage = "delete"
                result = await client.request(
                    "thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": item_id},
                )
                if result.get("deleted") is True:
                    deleted.add(item_id)
                elif result.get("deleted") is False:
                    failures.add("stage=delete reason=not_deleted")
                else:
                    raise _ProtocolError
    except TimeoutError:
        failures.add(f"stage={stage} reason=timeout")
    except (_ProtocolError, OSError, ValueError, RecursionError):
        failures.add(f"stage={stage} reason=exchange_failed")
    if failures:
        logger.warning("Codex wake withdrawal incomplete thread=%.8s deleted=%d/%d %s",
                       thread_id, len(deleted), len(expected), " ".join(sorted(failures)))
    return deleted
