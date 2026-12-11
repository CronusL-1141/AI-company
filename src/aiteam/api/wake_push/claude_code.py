"""Claude Code's wake push transport: one frame into the session's inbox socket (design §5.2).

A Claude Code session lists its inbox socket (``messagingSocketPath``) and the inbox
protocol it speaks (``peerProtocol``) in its record in ``<config folder>/sessions/``.
The transport reads the record in the target's own config folder, never the one a
request bound (that is the sender's), and writes one line:
``{"type":"user","message":{"content":<template>}}``. It sends no auth line, reads no
key file and holds no session's token, and the frame names no sender, mode, priority
or message id: the host treats it as a message from an outside peer, demotes it, and
applies the user's own inbox settings (accept, hold, refuse).

Before writing, the session must be reachable (checked before the merge rules and
again just before the write, since the record may have changed in between):

* the record's protocol is the one this transport speaks (``protocol_mismatch``):
  the host's version may change freely, its declared protocol may not;
* the session's process is not an ancestor of the API process (``api_ancestor``):
  the host lets its own children's messages past its inbox settings;
* the socket path is ``<pid>.sock`` for the record's process and is a socket file
  the API's user owns (``socket_invalid``). The check looks at what connecting
  reaches, as connecting does, links followed: only that same user can place a link
  in the host's socket folder, and that user can write to the socket anyway.

The write is one attempt with one budget for connecting and writing: no retry, no
second path, no read of any reply. ``written`` means the bytes went into the socket,
not that the session took them: a held, refused or dropped frame is ``written`` too.
Windows is out (``platform_unsupported``): its inbox is a named pipe that requires an
auth line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
from dataclasses import dataclass

import psutil

from aiteam.api import cc_config_scope, session_registry
from aiteam.api.wake_push import template
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import own_cc_config_dir
from aiteam.types import WakeStage, WakeUnavailable

logger = logging.getLogger(__name__)

# The inbox protocol this transport speaks (the record's ``peerProtocol``).
PEER_PROTOCOL = 1
# Connecting and writing the frame together, in seconds. The host closes a connection
# that has not sent a whole line within 30 seconds.
WRITE_BUDGET_S = 2.0

# Why a session cannot be reached: the push is skipped.
REGISTRY_MISSING = "registry_missing"  # no record of the session in its config folder now
PROTOCOL_MISMATCH = "protocol_mismatch"
API_ANCESTOR = "api_ancestor"
SOCKET_INVALID = "socket_invalid"
# Why a write failed.
WRITE_TIMEOUT = "timeout"
SOCKET_MISSING = "socket_missing"
CONNECT_REFUSED = "connect_refused"
WRITE_FAILED = "write_failed"


@dataclass(frozen=True)
class _Reach:
    """Where a session's frame goes, or why it cannot go."""

    socket_path: str = ""
    reason: str | None = None


def _api_ancestors() -> set[int] | None:
    """The process ids above the API process, or None when the chain could not be read."""
    try:
        return {process.pid for process in psutil.Process().parents()}
    except (psutil.Error, OSError):
        logger.warning("could not read the API process's parent chain", exc_info=True)
        return None


def _own_socket(path: str, pid: int) -> bool:
    """Whether ``path`` is ``<pid>.sock`` and reaches a socket file this process's user owns."""
    if not os.path.isabs(path) or os.path.basename(path) != f"{pid}.sock":
        return False
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()


def _reach(target: Target) -> _Reach:
    """Read the target's record in its own config folder and check it (blocking: run on a thread)."""
    with cc_config_scope.bound(target.config_dir or own_cc_config_dir()):
        record = session_registry.find_session(target.session_id)
    if record is None:
        return _Reach(reason=REGISTRY_MISSING)
    if record.peer_protocol != PEER_PROTOCOL:
        return _Reach(reason=PROTOCOL_MISMATCH)
    ancestors = _api_ancestors()
    if ancestors is None or record.pid in ancestors:
        return _Reach(reason=API_ANCESTOR)
    if not _own_socket(record.messaging_socket_path, record.pid):
        return _Reach(reason=SOCKET_INVALID)
    return _Reach(socket_path=record.messaging_socket_path)


def frame_bytes(text: str) -> bytes:
    """The one line the inbox takes: a user message whose content is the template text."""
    return (json.dumps({"type": "user", "message": {"content": text}}, ensure_ascii=False) + "\n").encode("utf-8")


async def _write(socket_path: str, line: bytes) -> str | None:
    """Connect, write the frame line, close; why that failed, or None. One attempt within the budget."""
    try:
        async with asyncio.timeout(WRITE_BUDGET_S):
            _, writer = await asyncio.open_unix_connection(socket_path)
            try:
                writer.write(line)
                writer.write_eof()
            finally:
                writer.close()
            # Closing flushes what is still buffered; a reset on the way surfaces here.
            await writer.wait_closed()
    except TimeoutError:
        return WRITE_TIMEOUT
    except FileNotFoundError:
        return SOCKET_MISSING
    except ConnectionRefusedError:
        return CONNECT_REFUSED
    except OSError:
        return WRITE_FAILED
    return None


class ClaudeCodeTransport:
    """The transport for Claude Code targets (aiteam.api.wake_push.transport.Transport)."""

    async def unavailable(self) -> str | None:
        return WakeUnavailable.PLATFORM_UNSUPPORTED if sys.platform == "win32" else None

    async def unreachable(self, target: Target) -> str | None:
        return (await asyncio.to_thread(_reach, target)).reason

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        try:
            text = await template.text_for(target, push)
        except template.TemplateInvalidError as exc:
            logger.info("wake push to session %s not rendered: its %s failed the check", target.session_id[:8], exc)
            return TransportResult(WakeStage.SKIPPED, template.TEMPLATE_INVALID)
        reach = await asyncio.to_thread(_reach, target)
        if reach.reason is not None:
            return TransportResult(WakeStage.SKIPPED, reach.reason)
        failure = await _write(reach.socket_path, frame_bytes(text))
        if failure is not None:
            logger.info("wake push to session %s not written: %s", target.session_id[:8], failure)
            return TransportResult(WakeStage.FAILED, failure)
        return TransportResult(WakeStage.WRITTEN)


# The instance the push package registers for Claude Code (aiteam.api.wake_push.transport.TRANSPORTS).
TRANSPORT = ClaudeCodeTransport()
