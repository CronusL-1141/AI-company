"""The wake push entry (docs/wake-layer-relocation-design.md sections 5.1, 6).

``wake_on_message`` is called once a message is stored: today only by
send_channel_message (machine check I26, item 1); the LAN peer delivery will be
the second caller, with its own ``WakeOrigin``. Its first statement reads the
cached switches: with no host live it returns, no registry read, no query, no row.
Otherwise it starts one background job for the message (aiteam.single_flight:
strong references, an end, drained at shutdown) and returns; the sender never
learns what came of it.

The job, per mention (deduplicated by what it names): the message's project
(``no_project``), addressing (aiteam.api.wake_push.addressing), whether the
target can be reached at all (the transport's ``unreachable``), whether anything
is left unread for the mentioned name on the channel (``already_read``); then,
under one process lock, merging and the fan-out cap (aiteam.api.wake_push.policy) and
the reservation of the row (``attempted``). Outside the lock, each reserved row
reads the switch again (``switched_off``) and asks the source's own check, if its
caller registered one (``SOURCE_CHECKS``), before the transport is called once:
no retry, no second path. One ledger row per mention of a message.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from starlette.requests import Request

from aiteam.api import session_presence
from aiteam.api.channel_identity import Address, address_of
from aiteam.api.wake_push import addressing, policy
from aiteam.api.wake_push.registry import TRANSPORTS
from aiteam.api.wake_push.specs import spec_for
from aiteam.api.wake_push.switches import live, live_for
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.clock import utc_now
from aiteam.single_flight import KeyedSingleFlight
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import (
    WAKE_MESSAGE_TABLE,
    ChannelMessage,
    HarnessId,
    WakeDelivery,
    WakeReason,
    WakeSender,
    WakeSource,
    WakeStage,
)

logger = logging.getLogger(__name__)

# The MCP session headers identify the sending host for same-host filtering.
# A Dashboard or script calling the local API directly may have neither.
CC_SESSION_HEADER = "x-cc-session-id"
CODEX_SESSION_HEADER = "x-aiteam-mcp-session-id"

# A source's own check before the transport (docs/lan-peer-accounts-design.md section
# 3.11.8 item 4): given the target and the push, a WakeReason value to skip it, or None.
# The channel source has none; the LAN delivery registers its own here.
SourceCheck = Callable[[Target, Push], Awaitable[str | None]]
SOURCE_CHECKS: dict[WakeSource, SourceCheck] = {}


@dataclass(frozen=True)
class WakeOrigin:
    """Who handed a message over: the caller (source) and the sending host."""

    source: WakeSource
    sender: WakeSender
    from_session: str = ""  # the sending Claude Code session's id (the template's display number only)

    @classmethod
    def of_channel_request(cls, request: Request) -> WakeOrigin:
        """A channel send: its host is told by the request's session headers (both or neither: unknown)."""
        headers = request.headers
        cc, codex = headers.get(CC_SESSION_HEADER, ""), headers.get(CODEX_SESSION_HEADER, "")
        if cc and not codex:
            sender = WakeSender.CLAUDE
        elif codex and not cc:
            sender = WakeSender.CODEX
        else:
            sender = WakeSender.UNKNOWN
        return cls(source=WakeSource.CHANNEL, sender=sender,
                   from_session=cc if sender == WakeSender.CLAUDE else "")


class _Jobs:
    """This process's push jobs and the lock that serializes decisions with reservations."""

    def __init__(self) -> None:
        self.flights = KeyedSingleFlight(
            recovery={"wake_push": "is not retried: the mention stays in the unread notice"}, label="wake push")
        self.decide = asyncio.Lock()


_jobs: _Jobs | None = None


def start() -> None:
    """Get ready to run push jobs (API startup, on the running loop)."""
    global _jobs  # noqa: PLW0603 - one process, one runner
    _jobs = _Jobs()


async def drain(timeout: float | None = None) -> None:
    """Let running push jobs finish, at most ``timeout`` seconds (API shutdown)."""
    global _jobs  # noqa: PLW0603 - one process, one runner
    jobs, _jobs = _jobs, None
    if jobs is not None:
        await jobs.flights.drain(timeout)


def wake_on_message(repo: StorageRepository, message: ChannelMessage, origin: WakeOrigin) -> None:
    """Push the mentions of a stored message to the sessions they name, in the background."""
    if not live():
        return
    if not message.mentions or _jobs is None:
        return
    key = ("wake_push", f"{origin.source.value}:{message.id}")
    _jobs.flights.submit(key, partial(_push, _jobs, repo, message, origin))


@dataclass
class _Reserved:
    row: WakeDelivery
    target: Target
    push: Push


@dataclass
class _Decision:
    """What one push job knows while it decides each mention of its message."""

    jobs: _Jobs
    store: WakePushStore
    identities: ChannelIdentityStore
    presence: session_presence.Presence | None
    unread: _Unread
    message: ChannelMessage
    origin: WakeOrigin
    hosts: frozenset[HarnessId]
    now: datetime

    async def of(self, mention: Address, targets_so_far: int) -> _Reserved | None:
        """Record why the mention is not pushed and return None, or reserve it and return the push."""
        message, store = self.message, self.store
        row = WakeDelivery(
            message_id=message.id, message_source=WAKE_MESSAGE_TABLE[self.origin.source],
            project_id=message.project_id or "", channel=message.channel, mention=mention.mention,
            kind=mention.kind, sender=self.origin.sender.value, stage=WakeStage.SKIPPED, decided_at=self.now,
        )
        if self.presence is None:
            await store.record(row.model_copy(update={"reason": WakeReason.NO_PROJECT}))
            return None
        addressed = await addressing.address(
            self.identities, store, self.presence, project_id=row.project_id, channel=message.channel,
            mention=mention, sender=self.origin.sender, spec=spec_for(self.origin.source),
            live=self.hosts, now=self.now)
        if addressed is None:
            return None
        if addressed.target is None:
            await store.record(row.model_copy(update={"reason": addressed.reason}))
            return None
        target = addressed.target
        row = row.model_copy(update={"target_harness": target.harness.value, "target_session_id": target.session_id,
                                     "level": addressed.level.value})
        reason = await _unreachable(target)
        count = 0 if reason else await self.unread.of(mention.name, message.channel)
        reason = reason or (WakeReason.ALREADY_READ if count == 0 else None)
        if reason:
            await store.record(row.model_copy(update={"reason": reason}))
            return None
        async with self.jobs.decide:
            reason = await policy.held_back(store, target, message.channel, self.now, targets_so_far=targets_so_far)
            if reason:
                await store.record(row.model_copy(update={"reason": reason}))
                return None
            row = row.model_copy(update={"stage": WakeStage.ATTEMPTED, "reserved_at": self.now})
            if not await store.record(row):
                return None  # this mention of the message was handled already
        push = Push(channel=message.channel, unread=count, from_host=self.origin.sender,
                    from_session=self.origin.from_session, source=self.origin.source)
        return _Reserved(row, target, push)


async def _push(jobs: _Jobs, repo: StorageRepository, message: ChannelMessage, origin: WakeOrigin) -> None:
    hosts = live()
    if not hosts:
        return
    now = utc_now()
    identities = ChannelIdentityStore(repo.db_url)
    project_id = message.project_id or ""
    presence = await session_presence.project(identities, project_id, now=now) if project_id else None
    decision = _Decision(jobs, WakePushStore(repo.db_url), identities, presence, _Unread(repo, project_id),
                         message, origin, hosts, now)
    reserved: list[_Reserved] = []
    for mention in _distinct(message.mentions):
        item = await decision.of(mention, len(reserved))
        if item is not None:
            reserved.append(item)
    await asyncio.gather(*(_send(decision.store, item) for item in reserved))


async def _send(store: WakePushStore, item: _Reserved) -> None:
    """Read the switch and the source's check again, then call the transport once."""
    if not live_for(item.target.harness):
        await store.finish(item.row.id, WakeStage.SKIPPED, reason=WakeReason.SWITCHED_OFF, at=utc_now())
        return
    refusal = await _source_refusal(item)
    transport = TRANSPORTS.get(item.target.harness)
    if refusal or transport is None:
        await store.finish(item.row.id, WakeStage.SKIPPED, reason=refusal or WakeReason.SWITCHED_OFF, at=utc_now())
        return
    try:
        result = await transport.deliver(item.target, item.push)
    except Exception:  # noqa: BLE001 - one transport's fault is this row's outcome, logged
        logger.warning("wake push: the %s transport raised", item.target.harness, exc_info=True)
        result = TransportResult(WakeStage.FAILED, WakeReason.TRANSPORT_ERROR)
    await store.finish(item.row.id, result.stage, reason=result.reason, detail=result.detail, at=utc_now())


async def _unreachable(target: Target) -> str | None:
    transport = TRANSPORTS.get(target.harness)
    if transport is None:
        return WakeReason.SWITCHED_OFF
    try:
        return await transport.unreachable(target)
    except Exception:  # noqa: BLE001 - a target the transport cannot judge is not pushed to
        logger.warning("wake push: the %s transport could not judge a target", target.harness, exc_info=True)
        return WakeReason.TRANSPORT_ERROR


async def _source_refusal(item: _Reserved) -> str | None:
    check = SOURCE_CHECKS.get(item.push.source)
    if check is None:
        return None
    try:
        return await check(item.target, item.push)
    except Exception:  # noqa: BLE001 - a check that cannot answer refuses
        logger.warning("wake push: the %s source check raised", item.push.source, exc_info=True)
        return WakeReason.TRANSPORT_ERROR


def _distinct(mentions: list[str]) -> list[Address]:
    """The message's mentions, one per thing named (``x`` and ``@x`` name the same)."""
    seen: dict[tuple[str, str], Address] = {}
    for mention in mentions:
        address = address_of(mention)
        seen.setdefault((address.kind, address.name), address)
    return list(seen.values())


class _Unread:
    """Unread counts by mentioned name in one project, read once per name."""

    def __init__(self, repo: StorageRepository, project_id: str) -> None:
        self._repo = repo
        self._project_id = project_id
        self._counts: dict[str, Mapping[str, int]] = {}

    async def of(self, name: str, channel: str) -> int:
        if name not in self._counts:
            channels, _ = await self._repo.count_channel_unread(name, self._project_id)
            self._counts[name] = {item["channel"]: item["count"] for item in channels}
        return self._counts[name].get(channel, 0)
