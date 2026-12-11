"""Hook observation for wake push: takeovers, reads, waits in flight and turns (design sections 4.7, 6).

The hook translator hands every event of a main session to ``WakePushObserver.observe``
(the call points of the channel identity observation), and the prompt-time notice
fetch hands each prompt to ``observe_turn``. Both begin with the switch check: while
no host is live they return before anything else, and a host whose pushes do not run
leaves no trace here. What is recorded, for a session of a live host, goes by what
the tool did, as its result reports it (``call_receipt``), in the project it worked in:

* a channel_send whose answer is the message it stored moves the session's send time
  on that message's channel, in that message's project, to its creation time: it
  took the conversation over. A send refused, or one whose answer did not reach the
  hook (a result cut for size), takes nothing over; nor does a read, an
  acknowledgement or a wait;
* a completed read is a read of its channel: channel_read in every project (it takes
  none), channel_wait in its project (the one given, or the session's own, as the
  tool resolves it), channel_read_ack in the project its answer names. The pushes
  written to the session there become ``read_confirmed``. A call whose result says it
  failed (refused by the MCP layer, or a failed answer: ``call_refused``) reads
  nothing; a result that did not reach the hook is no failure, but then an
  acknowledgement names no project;
* a channel_wait's start registers a wait in flight on its channel, in its project,
  until its deadline (aiteam.api.wake_push.policy.wait_deadline); its completion, any
  later event of the session or a turn ends it;
* a turn (the prompt-time notice fetch, F57) ends the session's waits and gives its
  written pushes their first turn: ``observed_turn`` when within a minute of the write.

Event times are origin times, so a replayed event never moves a newer record back.
Observation never fails the hook: errors are logged and dropped. Nothing here writes
a read watermark (I26, item 7).
"""

from __future__ import annotations

import logging
from datetime import datetime

from aiteam.api.channel_identity_observer import bare_tool_name, call_arguments, call_id, call_receipt, call_refused
from aiteam.api.wake_push import policy
from aiteam.api.wake_push.switches import live, live_for
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import ChannelSessionIdentity, HarnessId

logger = logging.getLogger(__name__)

# The notice fetch of this hook event is a turn of the session (both hosts name it so).
TURN_EVENT = "UserPromptSubmit"
SEND = "channel_send"
WAIT = "channel_wait"
ACK = "channel_read_ack"
READS = frozenset({"channel_read", WAIT, ACK})
# A turn this soon after a write is recorded as observed_turn.
OBSERVED_TURN_SECONDS = 60


class WakePushObserver:
    """Per-process observation state: the sessions with a wait in flight."""

    def __init__(self, repo: StorageRepository) -> None:
        self._repo = repo
        self._waiting: set[str] = set()

    async def observe(self, payload: dict, *, main: bool, at: datetime) -> None:
        """Record what one hook event of a main session says about its channel use."""
        if not live():
            return
        harness = HarnessId.CODEX if payload.get("harness") == HarnessId.CODEX else HarnessId.CLAUDE_CODE
        session_id = payload.get("session_id")
        if not main or not live_for(harness) or not isinstance(session_id, str) or not session_id:
            return
        event = payload.get("hook_event_name")
        tool = bare_tool_name(payload.get("tool_name"))
        channel_call = event in ("PreToolUse", "PostToolUse") and (tool == SEND or tool in READS)
        if session_id not in self._waiting and not channel_call:
            return
        try:
            store = WakePushStore(self._repo.db_url)
            if session_id in self._waiting and not (tool == WAIT and event == "PostToolUse"):
                self._waiting.discard(session_id)
                await store.end_waits(session_id, now=at)
            if channel_call:
                await self._channel_call(store, payload, event == "PostToolUse", tool, session_id, harness, at)
        except Exception:  # noqa: BLE001 - observation must never fail the hook
            logger.warning("wake push observation failed", exc_info=True)

    async def _channel_call(self, store: WakePushStore, payload: dict, completed: bool, tool: str,
                            session_id: str, harness: HarnessId, at: datetime) -> None:
        identity = await ChannelIdentityStore(self._repo.db_url).get(session_id)
        if identity is None:
            return  # outside every registered project
        arguments = call_arguments(payload) or {}
        channel = arguments.get("channel")
        if not completed:
            if tool == WAIT and isinstance(channel, str) and channel:
                await store.start_wait(_wait_project(arguments, identity), channel, session_id, harness,
                                       call_id(payload) or "", policy.wait_deadline(arguments, at), now=at)
                self._waiting.add(session_id)
            return
        if tool == SEND:
            await self._took_over(store, call_receipt(payload), session_id, harness, at)
            return
        if tool == WAIT:
            self._waiting.discard(session_id)
            await store.end_waits(session_id, now=at)
        if not isinstance(channel, str) or not channel or call_refused(payload):
            return
        if tool == ACK:
            project = (call_receipt(payload) or {}).get("project_id")
            if not isinstance(project, str) or not project:
                return
        else:
            project = _wait_project(arguments, identity) if tool == WAIT else None
        await store.record_read(project, channel, session_id, harness, at, now=at)

    @staticmethod
    async def _took_over(store: WakePushStore, receipt: dict | None, session_id: str, harness: HarnessId,
                         at: datetime) -> None:
        message_id = receipt.get("id") if receipt is not None else None
        stored = await store.stored_message(message_id) if isinstance(message_id, str) and message_id else None
        if stored is None:
            return  # the send stored nothing, or its answer did not reach the hook: no takeover
        project_id, channel, created_at = stored
        if project_id:
            await store.record_sent(project_id, channel, session_id, harness, created_at, now=at)


async def observe_turn(repo: StorageRepository, host: str, session_id: str, at: datetime) -> None:
    """A session started a turn (its prompt-time notice fetch): waits end, written pushes get their turn."""
    if not live():
        return
    harness = HarnessId.CODEX if host == "codex" else HarnessId.CLAUDE_CODE
    if not live_for(harness) or not session_id:
        return
    try:
        store = WakePushStore(repo.db_url)
        if await store.turn_pending(session_id):
            await store.record_turn(session_id, at, observed_within_s=OBSERVED_TURN_SECONDS)
    except Exception:  # noqa: BLE001 - the notice fetch must not fail for this
        logger.warning("wake push turn observation failed", exc_info=True)


def _wait_project(arguments: dict, identity: ChannelSessionIdentity) -> str:
    """The project a channel_wait looks in: the one given, else the session's (as the tool resolves an empty one)."""
    project = arguments.get("project_id")
    return project if isinstance(project, str) and project else identity.project_id
