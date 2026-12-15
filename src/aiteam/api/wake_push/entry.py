"""The wake push entry (docs/wake-native-local-design.md sections 3.5, 3.8).

``wake_on_message`` is called once a message is stored: today only by
send_channel_message (machine check I26, item 1); the LAN peer delivery will be
the second caller, with its own ``WakeOrigin``. Its first statement reads the
cached switches: with no host live it returns, no registry read, no query, no row.
Otherwise it starts one background job for the message (aiteam.single_flight:
strong references, an end, drained at shutdown). The caller can see why
mentions were skipped without waiting for a transport or changing the job.

The source spec supplies the unread and holdback rules. The job addresses each
distinct mention, checks whether its target can be reached and has unread mail,
and reserves its ledger row under one process lock with any applicable LAN
holdbacks. A direct delivery checks reachability once for all mentions that
address the same session in the message.
The host's reservation policy decides which mentions share an earlier delivery.
Outside the lock, each push checks the switch and any required source check,
tries the transport once, and records the result on all of its reserved rows.
Merging adds no input. Only the host's follow-up can run for a merged message.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from weakref import WeakValueDictionary

from starlette.requests import Request

from aiteam.api import session_presence
from aiteam.api.channel_identity import project_presence
from aiteam.api.channel_recipients import resolve_mention
from aiteam.api.wake_push import addressing, policy
from aiteam.api.wake_push.registry import RESERVATIONS, TRANSPORTS
from aiteam.api.wake_push.reservations import Reservation
from aiteam.api.wake_push.specs import SourceSpec, spec_for
from aiteam.api.wake_push.switches import live, live_for
from aiteam.api.wake_push.transport import Push, Target, Transport, TransportResult
from aiteam.clock import ensure_utc, utc_now
from aiteam.single_flight import KeyedSingleFlight
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import (
    WAKE_MESSAGE_TABLE,
    ChannelMessage,
    ChannelSessionIdentity,
    HarnessId,
    WakeDelivery,
    WakeLevel,
    WakeReason,
    WakeSender,
    WakeSource,
    WakeStage,
    mention_target,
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
    from_session: str = ""  # the sending Claude Code session from the host header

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
        self.reservations = {host: factory() for host, factory in RESERVATIONS.items()}


_jobs: _Jobs | None = None
_settlement_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def settlement_lock(session_id: str) -> asyncio.Lock:
    """Order a target's transport result commit and turn observation on the API loop."""
    lock = _settlement_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _settlement_locks[session_id] = lock
    return lock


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


@dataclass
class WakeReceipt:
    """Decisions made before transport, shared only within one send on the API loop."""

    skipped: list[tuple[str, str]] = field(default_factory=list)
    has_codex_target: bool = False
    presence: session_presence.Presence | None = field(default=None, repr=False)
    scheduled: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)


def wake_on_message(repo: StorageRepository, message: ChannelMessage, origin: WakeOrigin) -> WakeReceipt | None:
    """Push the mentions of a stored message to the sessions they name, in the background."""
    if not live():
        return
    if not message.mentions or _jobs is None:
        return
    key = ("wake_push", f"{origin.source.value}:{message.id}")
    receipt = WakeReceipt()
    _jobs.flights.submit(key, partial(_push, _jobs, repo, message, origin, receipt))
    return receipt


@dataclass(frozen=True)
class _Candidate:
    target: Target
    target_name: str
    row: WakeDelivery


@dataclass(frozen=True)
class _Reserved:
    target: Target
    push: Push
    reservation: Reservation


@dataclass
class _Decision:
    """What one push job knows while it decides each mention of its message."""

    jobs: _Jobs
    store: WakePushStore
    repo: StorageRepository
    identities: ChannelIdentityStore
    presence: session_presence.Presence | None
    message: ChannelMessage
    origin: WakeOrigin
    spec: SourceSpec
    hosts: frozenset[HarnessId]
    now: datetime
    receipt: WakeReceipt

    async def address(self, mention: str, holder: ChannelSessionIdentity | None) -> _Candidate | None:
        """Find the mention's target, recording the reason if it cannot be addressed."""
        message = self.message
        row = WakeDelivery(
            message_id=message.id, message_source=WAKE_MESSAGE_TABLE[self.origin.source],
            project_id=message.project_id or "", channel=message.channel, mention=mention,
            kind="name", sender=self.origin.sender.value, stage=WakeStage.SKIPPED, decided_at=self.now,
        )
        if self.presence is None:
            await self._skip(row, WakeReason.NO_PROJECT)
            return None
        addressed = await addressing.address(
            self.identities, self.presence, project_id=row.project_id, mention=mention, holder=holder,
            sender=self.origin.sender, spec=self.spec, live=self.hosts,
        )
        if addressed is None:
            return None
        if addressed.target is None:
            await self._skip(row, addressed.reason)
            return None
        target = addressed.target
        if target.receipt_id:
            self.receipt.has_codex_target = True
        row = row.model_copy(update={"target_harness": target.harness.value, "target_session_id": target.session_id,
                                     "level": WakeLevel.SOLE.value})
        return _Candidate(target, addressed.name, row)

    async def reserve(self, candidates: list[_Candidate], targets_so_far: int,
                      reply_to: str) -> Callable[[], Awaitable[None]] | None:
        """Reserve a new delivery or return the host's follow-up on a merge."""
        target = candidates[0].target
        pending = await self._unread_candidates(candidates, await _unreachable(target))
        if not pending:
            return None
        message, store = self.message, self.store
        async with self.jobs.decide:
            if self.spec.merge:
                reason = await policy.held_back(store, target, message.channel, self.now, targets_so_far=targets_so_far)
                if reason:
                    for candidate, _ in pending:
                        await self._skip(candidate.row, reason)
                    return None
            fields = {
                "stage": WakeStage.ATTEMPTED, "reserved_at": self.now,
                "sender_session_id": self.origin.from_session or None, "target_window_id": target.window_id,
            }
            rows = [candidate.row.model_copy(update=fields) for candidate, _ in pending]
            reservation = await self.jobs.reservations[target.harness].reserve(store, target, rows)
        if not reservation.row_ids:
            return None
        if reservation.after_merge is not None:
            return partial(_after_merge, target.harness, reservation.after_merge)
        first, count = next(pair for pair in pending if pair[0].row.id == reservation.row_ids[0])
        push = Push(channel=message.channel, unread=count, from_host=self.origin.sender,
                    from_session=self.origin.from_session, source=self.origin.source)
        if target.receipt_id:
            push = replace(push, codex_wake_id=target.receipt_id, mention=first.target_name)
        elif self.spec.advance_on_turn:
            push = replace(push, mention=first.target_name, sender=message.sender, content=message.content,
                           reply_to=reply_to)
        return partial(_send, store, _Reserved(target, push, reservation), self.spec)

    async def _unread_candidates(self, candidates: list[_Candidate],
                                 unreachable: TransportResult | None) -> list[tuple[_Candidate, int]]:
        if unreachable is not None:
            for candidate in candidates:
                await self._skip(candidate.row, unreachable.reason, detail=unreachable.detail)
            return []
        pending = []
        for candidate in candidates:
            count = await self._unread_count(mention_target(candidate.row.mention))
            if count:
                pending.append((candidate, count))
            else:
                await self._skip(candidate.row, WakeReason.ALREADY_READ)
        return pending

    async def _skip(self, row: WakeDelivery, reason: str | None, *, detail: str = "") -> None:
        if reason:
            self.receipt.skipped.append((row.mention, reason))
        await self.store.record(row.model_copy(update={"reason": reason, "detail": detail}))

    async def _unread_count(self, name: str) -> int:
        """A direct delivery checks its own message. A pointer counts the channel's unread messages."""
        message = self.message
        project_id = message.project_id or ""
        if self.spec.advance_on_turn:
            cursor = await self.repo.get_channel_cursor(name, message.channel, project_id)
            return int(cursor is None or ensure_utc(message.created_at) > ensure_utc(cursor.last_read_at))
        channels, _ = await self.repo.count_channel_unread(name, project_id)
        return next((item["count"] for item in channels if item["channel"] == message.channel), 0)


async def _push(jobs: _Jobs, repo: StorageRepository, message: ChannelMessage, origin: WakeOrigin,
                receipt: WakeReceipt) -> None:
    hosts = live()
    if not hosts:
        receipt.ready.set()
        return
    now = utc_now()
    identities = ChannelIdentityStore(repo.db_url)
    project_id = message.project_id or ""
    presence = await project_presence(repo, identities, project_id, now=now) if project_id else None
    receipt.presence = presence
    spec = spec_for(origin.source)
    store = WakePushStore(repo.db_url)
    decision = _Decision(jobs, store, repo, identities, presence, message, origin, spec, hosts, now, receipt)
    mentions = _distinct(message.mentions)
    names = set(mentions)
    if spec.advance_on_turn:
        names.add(message.sender)
    holders = await identities.by_names(project_id, names) if project_id else {}
    groups: dict[tuple[HarnessId, str] | str, list[_Candidate]] = {}
    for name, mention in mentions.items():
        candidate = await decision.address(mention, holders.get(name))
        if candidate is None:
            continue
        target = candidate.target
        key = (target.harness, target.session_id) if spec.advance_on_turn else candidate.row.id
        groups.setdefault(key, []).append(candidate)
    reply_to = _reply_name(message.sender, holders.get(message.sender), origin.from_session)
    reserved: list[Callable[[], Awaitable[None]]] = []
    for candidates in groups.values():
        item = await decision.reserve(candidates, len(reserved), reply_to)
        if item is not None:
            reserved.append(item)
    receipt.scheduled = bool(reserved)
    receipt.ready.set()
    await asyncio.gather(*(run() for run in reserved))


async def _after_merge(host: HarnessId, action: Callable[[Transport], Awaitable[None]]) -> None:
    transport = TRANSPORTS.get(host)
    if transport is not None and live_for(host):
        try:
            await action(transport)
        except Exception:  # noqa: BLE001 - the original receipt still owns the merged rows
            logger.warning("wake push: the %s merge follow-up failed", host, exc_info=True)


async def on_inbox_ack(repo: StorageRepository, project_id: str, reader: str) -> None:
    """Reconcile the recipient's fully read groups, including ones from an earlier window."""
    if not live_for(HarnessId.CODEX):
        return
    identities = ChannelIdentityStore(repo.db_url)
    identity = await identities.by_name(project_id, reader)
    if not identity or identity.harness != HarnessId.CODEX:
        return
    await _withdraw_for_recipient(repo, identities, identity)


async def on_codex_resume(repo: StorageRepository, session_id: str, host: tuple[int, float]) -> None:
    """Reconcile a recovered thread under its new process, without scanning other queues."""
    if not live_for(HarnessId.CODEX):
        return
    identities = ChannelIdentityStore(repo.db_url)
    identity = await identities.get(session_id)
    if identity and identity.harness == HarnessId.CODEX:
        await _withdraw_for_recipient(repo, identities, identity, resumed_host=host)


async def _withdraw_for_recipient(repo: StorageRepository, identities: ChannelIdentityStore,
                                  identity: ChannelSessionIdentity, *,
                                  resumed_host: tuple[int, float] | None = None) -> None:
    withdraw = getattr(TRANSPORTS.get(HarnessId.CODEX), "withdraw_acknowledged", None)
    if not withdraw:
        return
    project_id = identity.project_id
    store = WakePushStore(repo.db_url)
    rows = await store.acknowledged_queues(project_id, identity.session_id)
    if not rows:
        return
    presence = await project_presence(repo, identities, project_id)
    base = Target(identity.session_id, HarnessId.CODEX, project_id, identity.cwd, None)
    target = await addressing.codex_target(identities, presence, base, direct=False)
    if not target or not target.codex_window:
        logger.warning("Codex wake withdrawal stopped stage=window reason=no_unique_writer")
        return
    writer = target.codex_window
    if resumed_host and (writer.kind != "standalone" or (writer.pid, writer.process_start_token) != resumed_host):
        logger.warning("Codex wake withdrawal stopped stage=window reason=resume_host_changed")
        return
    await withdraw(store, target, rows)


async def _send(store: WakePushStore, item: _Reserved, spec: SourceSpec) -> None:
    result = await _deliver(item, spec)
    finished_at = utc_now()
    written = result.stage == WakeStage.WRITTEN
    body_sent = not item.target.receipt_id if spec.advance_on_turn and written else None
    route = result.codex_route or (item.reservation.default_route if written else "")
    async with settlement_lock(item.target.session_id):
        await store.finish_many(item.reservation.row_ids, result.stage, reason=result.reason, detail=result.detail,
                                at=finished_at, target_idle=result.target_idle, body_sent=body_sent,
                                queue_item_id=result.queue_item_id, codex_route=route)
    # The recipient can ACK before the transport hands back the native item ID.
    target = item.target
    withdraw = getattr(TRANSPORTS.get(target.harness), "withdraw_acknowledged", None)
    if written and result.queue_item_id and target.receipt_id and withdraw and live_for(target.harness):
        try:
            rows = await store.acknowledged_queues(target.project_id, target.session_id, wake_id=target.receipt_id)
            if rows:
                await withdraw(store, target, rows)
        except Exception:  # noqa: BLE001 - a late withdrawal cannot fail a committed delivery
            logger.warning("Codex wake withdrawal failed after a queue receipt")


async def _deliver(item: _Reserved, spec: SourceSpec) -> TransportResult:
    """Read the switch and the source's check again, then call the transport once."""
    if not live_for(item.target.harness):
        return TransportResult(WakeStage.SKIPPED, WakeReason.SWITCHED_OFF)
    refusal = await _source_refusal(item) if spec.check_source else None
    transport = TRANSPORTS.get(item.target.harness)
    if refusal or transport is None:
        return TransportResult(WakeStage.SKIPPED, refusal or WakeReason.SWITCHED_OFF)
    try:
        return await transport.deliver(item.target, item.push)
    except Exception:  # noqa: BLE001 - one transport's fault is recorded on its rows
        logger.warning("wake push: the %s transport raised", item.target.harness, exc_info=True)
        return TransportResult(WakeStage.FAILED, WakeReason.TRANSPORT_ERROR)


async def _unreachable(target: Target) -> TransportResult | None:
    transport = TRANSPORTS.get(target.harness)
    if transport is None:
        return TransportResult(WakeStage.SKIPPED, WakeReason.SWITCHED_OFF)
    try:
        answer = await transport.unreachable(target)
        if isinstance(answer, str):
            return TransportResult(WakeStage.SKIPPED, answer)
        return answer
    except Exception:  # noqa: BLE001 - a target the transport cannot judge is not pushed to
        logger.warning("wake push: the %s transport could not judge a target", target.harness, exc_info=True)
        return TransportResult(WakeStage.SKIPPED, WakeReason.TRANSPORT_ERROR)


async def _source_refusal(item: _Reserved) -> str | None:
    check = SOURCE_CHECKS.get(item.push.source)
    if check is None:
        return None
    try:
        return await check(item.target, item.push)
    except Exception:  # noqa: BLE001 - a check that cannot answer refuses
        logger.warning("wake push: the %s source check raised", item.push.source, exc_info=True)
        return WakeReason.TRANSPORT_ERROR


def _distinct(mentions: list[str]) -> dict[str, str]:
    """Keep the first spelling of a name (``x`` and ``@x`` name the same)."""
    by_name: dict[str, str] = {}
    for mention in mentions:
        by_name.setdefault(mention_target(mention), mention)
    return by_name


def _reply_name(sender: str, holder: ChannelSessionIdentity | None, from_session: str) -> str:
    """Offer a reply to the current name. The default label may be anonymous."""
    if holder is None or holder.name != sender or (sender == "agent" and holder.session_id != from_session):
        return ""
    return sender if resolve_mention(sender, holder.project_id, holder).reason is None else ""
