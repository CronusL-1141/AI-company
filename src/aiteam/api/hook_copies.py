"""One hook event, two entries: which arrival is the second copy of an event already handled.

A session opened before an update keeps its old hook registration until it restarts, and
Claude Code can run that one next to the new one: the same event then arrives at
``/api/hooks/event`` (the forwarding script) and at ``/api/hooks/cc`` (Claude Code itself).
Handling both would record it twice. The receipts (aiteam.api.hook_receipts) only see
redeliveries at the script's entry, and the new entry writes none, so what one entry has
handled is remembered here, in this process: the two copies arrive within seconds.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from enum import StrEnum

from aiteam.types import HarnessId


class HookEntry(StrEnum):
    """Where a hook event came in."""

    SCRIPT = "script"  # /api/hooks/event: a hook process forwarded it
    HTTP = "http"      # /api/hooks/cc: Claude Code posted it


class HookCopies:
    """The events handled lately, by entry. One per HookTranslator."""

    # An event without a tool_use_id has no identity but its content, and a session can
    # repeat the same content (two empty Stops), so its record is short-lived and answers
    # for one copy only. Both copies leave the host together; the script's may wait for
    # its interpreter to start on a busy machine.
    CONTENT_WINDOW_SECONDS = 30.0
    MAX_EVENTS = 4096

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._handled: OrderedDict[tuple, tuple[HookEntry, float]] = OrderedDict()

    def is_copy(self, data: dict, entry: HookEntry) -> bool:
        """Whether the event was already handled at the other entry; if not, ``entry`` handles it now."""
        if data.get("harness") == HarnessId.CODEX:
            return False
        key = self._key(data)
        by_content = key[0] == "content"
        handler, at = self._handled.get(key, (None, 0.0))
        if by_content and self._clock() - at > self.CONTENT_WINDOW_SECONDS:
            handler = None
        # The script's own redelivery is the receipts' to answer.
        copy = handler is not None and (handler is not entry or (entry is HookEntry.HTTP and not by_content))
        if copy and by_content:
            del self._handled[key]
        elif not copy:
            self._handled[key] = (entry, self._clock())
            self._handled.move_to_end(key)
            while len(self._handled) > self.MAX_EVENTS:
                self._handled.popitem(last=False)
        return copy

    def forget(self, data: dict) -> None:
        """The handling failed: the other copy may still be handled."""
        self._handled.pop(self._key(data), None)

    @staticmethod
    def _key(data: dict) -> tuple:
        session_id, event = data.get("session_id"), data.get("hook_event_name")
        tool_use_id = data.get("tool_use_id")
        if isinstance(tool_use_id, str) and tool_use_id:
            return "tool", session_id, event, tool_use_id
        content = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
        return "content", hashlib.sha256(content).digest()
