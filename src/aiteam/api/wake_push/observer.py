"""Hook observation for wake push: takeovers, reads and turns (design sections 4.7, 6).

The hook translator hands every event of a main session to ``WakePushObserver.observe``
(the call points of the channel identity observation), and the prompt-time notice
fetch hands each prompt to ``observe_turn``. Both begin with the switch check: while
no host is live they return before anything else, and a host whose pushes do not run
leaves no trace here. What is recorded, for a session of a live host, goes by what
the tool did, as its result reports it (``call_receipt``), in the project it worked in:

* a channel_send whose answer is the message it stored moves the session's send time
  on that message's channel, in that message's project, to its creation time: it
  took the conversation over. A send refused, or one whose answer did not reach the
  hook (a result cut for size), takes nothing over; nor does a read or an
  acknowledgement;
* a completed read is a read of its channel: channel_read in every project (it takes
  none), channel_read_ack in the project its answer names. A read records its time
  and leaves Codex reminders unconfirmed. A call whose result says it failed (refused by
  the MCP layer, or a failed answer: ``call_refused``) reads nothing; a result that
  did not reach the hook is no failure, but then an acknowledgement names no project;
* a prompt-time notice fetch confirms eligible deliveries before the unread
  notice is computed. A direct Codex input must carry its own wake id.
  Only a contiguous prefix can advance a name's channel cursor.

Event times are origin times, so a replayed event never moves a newer record back.
Observation never fails the hook. A failed turn rolls back both ledger and cursors.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.api import codex_views
from aiteam.api.channel_identity_observer import bare_tool_name, call_arguments, call_receipt, call_refused
from aiteam.api.wake_push.entry import settlement_lock
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.api.wake_push.status import OBSERVED_TURN_SECONDS
from aiteam.api.wake_push.switches import live, live_for
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.connection import unit_of_work
from aiteam.storage.repository import StorageRepository, is_full_uuid
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import Agent, HarnessId, mention_target

logger = logging.getLogger(__name__)

# The notice fetch of this hook event is a turn of the session (both hosts name it so).
TURN_EVENT = "UserPromptSubmit"
SEND = "channel_send"
ACK = "channel_read_ack"
READS = frozenset({"channel_read", ACK})

# The store stops waiting for its lock first. Leave room for the commit and
# for the completion response within the sender's 1.5 s primary request.
_HINT_MAX_AGE_S = 1.2
_HINT_BUDGET_S = 0.15


class WakePushObserver:
    """Record channel sends and reads reported by main-session hooks."""

    def __init__(self, repo: StorageRepository) -> None:
        self._repo = repo

    async def tool_hint(self, actor: Agent, payload: dict) -> dict | None:
        """Offer only a pointer to the live root. Never confirm a queued input here."""
        pid, started = actor.codex_host_pid, actor.codex_host_started_at
        turn = payload.get("turn_id")
        sent = payload.get("_codex_completion_observed_at")
        if not (live_for(HarnessId.CODEX) and pid and started is not None and actor.session_id
                and isinstance(turn, str) and is_full_uuid(turn) and turn == turn.lower()
                and isinstance(sent, str) and len(sent) <= 64):
            return None
        try:
            now = utc_now()
            if not 0 <= (now - datetime.fromisoformat(sent)).total_seconds() < _HINT_MAX_AGE_S:
                return None
            async with asyncio.timeout(_HINT_BUDGET_S):
                claimed = await WakePushStore(self._repo.db_url).claim_codex_hint(
                    None, actor.session_id, now=now, window_id=codex_views.terminal_public_id(pid, started),
                )
        except (ValueError, TypeError, TimeoutError):
            return None
        except Exception as exc:  # noqa: BLE001 - an optional hint must not lose the completion receipt
            logger.warning("Codex tool hint unavailable (%s)", type(exc).__name__)
            return None
        if claimed is None:
            return None
        channel, wake_id, count = claimed
        return {"channel": channel, "wake_id": wake_id, "count": count, "session_id": actor.session_id,
                "turn_id": turn}

    async def observe(self, payload: dict, *, main: bool, at: datetime) -> None:
        """Record what one hook event of a main session says about its channel use."""
        if not live():
            return
        harness = HarnessId.CODEX if payload.get("harness") == HarnessId.CODEX else HarnessId.CLAUDE_CODE
        session_id = payload.get("session_id")
        if not main or not live_for(harness) or not isinstance(session_id, str) or not session_id:
            return
        if payload.get("hook_event_name") != "PostToolUse":
            return
        tool = bare_tool_name(payload.get("tool_name"))
        if tool != SEND and tool not in READS:
            return
        try:
            store = WakePushStore(self._repo.db_url)
            await self._channel_call(store, payload, tool, session_id, harness, at)
        except Exception:  # noqa: BLE001 - observation must never fail the hook
            logger.warning("wake push observation failed", exc_info=True)

    async def _channel_call(self, store: WakePushStore, payload: dict, tool: str,
                            session_id: str, harness: HarnessId, at: datetime) -> None:
        if await ChannelIdentityStore(self._repo.db_url).get(session_id) is None:
            return  # outside every registered project
        if tool == SEND:
            await self._took_over(store, call_receipt(payload), session_id, harness, at)
            return
        channel = (call_arguments(payload) or {}).get("channel")
        if not isinstance(channel, str) or not channel or call_refused(payload):
            return
        project = (call_receipt(payload) or {}).get("project_id") if tool == ACK else None
        if tool == ACK and (not isinstance(project, str) or not project):
            return
        await store.record_read(project, channel, session_id, harness, at, now=at,
                                delivery_sources=delivery_sources())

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


async def observe_turn(repo: StorageRepository, host: str, session_id: str, at: datetime, *,
                       codex_wake_id: str = "") -> None:
    """Record the first turn after written pushes, at the prompt-time notice fetch."""
    if not live():
        return
    harness = HarnessId.CODEX if host == "codex" else HarnessId.CLAUDE_CODE
    if not live_for(harness) or not session_id:
        return
    wake_id = codex_wake_id if harness == HarnessId.CODEX else ""
    try:
        store = WakePushStore(repo.db_url)
        affected: set[tuple[str, str, str]] = set()

        async def record(session: AsyncSession) -> None:
            if wake_id:
                confirmed = await store.confirm_codex_input(session, session_id, wake_id, at, delivery_sources())
                affected.update((project, channel, mention_target(name)) for project, channel, name in confirmed)
            rows = await store.record_turn(
                session_id, at, observed_within_s=OBSERVED_TURN_SECONDS,
                delivery_sources=delivery_sources(), session=session,
            )
            affected.update((project, channel, mention_target(name)) for project, channel, name in rows)

        # A successful transport may still be committing its result when the
        # target asks for notices. Wait for that commit, never for the transport.
        async with settlement_lock(session_id):
            if not wake_id and not await store.unturned_write(session_id):
                return
            async with unit_of_work(record, repo.db_url):
                for project_id, channel, reader in affected:
                    await _advance_delivered_cursor(repo, project_id, channel, reader)
    except Exception:  # noqa: BLE001 - the notice fetch must not fail for this
        logger.warning("wake push turn observation failed", exc_info=True)


async def _advance_delivered_cursor(repo: StorageRepository, project_id: str, channel: str, reader: str) -> None:
    end = await repo.delivered_channel_prefix(reader, channel, project_id, delivery_sources())
    if end is not None:
        await repo.set_channel_cursor(reader, channel, project_id, end)
