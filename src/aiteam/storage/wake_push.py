"""Wake push rows: what sessions did on channels, and the ledger of pushes (two local tables).

* ``channel_wake_bindings``: per (project, channel, session) the latest read;
* ``channel_wake_deliveries``: the ledger, one row per mention of a message.

The API resolves recipients and selects transports. This module records the
outcomes and checks whether a Codex group still accepts merges when reserving
another wake. A row counts as an attempt from its reservation unless the
transport reports ``skipped``.

Nothing here touches read watermarks (machine check I26, item 7).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import and_, case, func, literal_column, or_, select, true, tuple_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from aiteam.clock import utc_now
from aiteam.storage.channel_identities import BASE, DECLARED
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import (
    ChannelMessageModel,
    ChannelSessionIdentityModel,
    ChannelSessionNameModel,
    ChannelWakeBindingModel,
    ChannelWakeDeliveryModel,
)
from aiteam.storage.repository import channel_cursor_covers_mention, is_full_uuid
from aiteam.types import (
    CODEX_SILENCE_SECONDS,
    WAKE_MESSAGE_TABLE,
    HarnessId,
    WakeBinding,
    WakeDelivery,
    WakeReason,
    WakeSource,
    WakeStage,
)

# A transport's failure detail as the ledger keeps it; transports cut it to this length too.
DETAIL_MAX_CHARS = 200
CODEX_WITHDRAWN = "codex_queue_withdrawn"
CODEX_SKIP_REQUESTED = "codex_skip_requested"
CODEX_RESERVATION_TIMEOUT = timedelta(minutes=30)
_CODEX_CONFIRMATION_TIMEOUT = timedelta(seconds=CODEX_SILENCE_SECONDS)
_HINT_LOCK_WAIT_S = 0.05
_HINT_QUERY_TIMEOUT_S = 0.08
_HINT_ROUTES = ("pending", "queue_only")
_QUEUE_ROUTES = ("queue", "queue_only", "resume")
_HINT_IN_FLIGHT: set[tuple[str, str | None, str, str]] = set()
_CHANNEL = WAKE_MESSAGE_TABLE[WakeSource.CHANNEL]
_BIND = ChannelWakeBindingModel
_ROW = ChannelWakeDeliveryModel
_EFFECT = (WakeStage.DELIVERED.value, WakeStage.OBSERVED_TURN.value, WakeStage.READ_CONFIRMED.value)
_WRITTEN = (WakeStage.WRITTEN.value, *_EFFECT)
_CC = _ROW.target_harness == HarnessId.CLAUDE_CODE.value
_CODEX = _ROW.target_harness == HarnessId.CODEX.value
_POINTER = _ROW.codex_route != ""
_COUNTED = and_(_ROW.reserved_at.is_not(None), _ROW.stage != WakeStage.SKIPPED.value)
logger = logging.getLogger(__name__)


class _QueuedCodexRoot(NamedTuple):
    row_id: str
    queue_item_id: str
    wake_id: str


def _written_without_news(before: datetime):
    """A write from before ``before`` with neither a turn nor a read recorded since (one that reads as unknown)."""
    return and_(_ROW.stage == WakeStage.WRITTEN.value, _ROW.transport_at < before,
                _ROW.turn_at.is_(None), _ROW.read_at.is_(None))


def _confirms_delivery(sources: frozenset[str]):
    """Rows with proof that the transport carried the message body under a direct-delivery spec."""
    return and_(_ROW.message_source.in_(sorted(sources)), _ROW.body_sent.is_(True), ~_POINTER)


def _channel_acknowledged(row=_ROW):
    """Whether a name addressed by this submission has a cursor covering this message."""
    alias = aliased(_ROW)
    message = ChannelMessageModel
    covered = select(1).select_from(alias).join(
        message, message.id == alias.message_id,
    ).where(
        _codex_group_matches(alias, row),
        alias.message_id == row.message_id,
        alias.channel == row.channel,
        message.project_id == row.project_id,
        message.channel == row.channel,
        channel_cursor_covers_mention(message.project_id, message.channel, alias.mention, message.created_at),
    ).correlate(row).exists()
    return and_(row.target_harness == HarnessId.CODEX, row.message_source == _CHANNEL,
                row.codex_wake_id.is_not(None), covered)


def _codex_group_acknowledged():
    """Each distinct message in the group is covered by at least one of its addressed names."""
    member = aliased(_ROW)
    unread = select(1).where(
        _codex_group_matches(member, _ROW), ~_channel_acknowledged(member),
    ).correlate(_ROW).exists()
    return and_(_ROW.message_source == _CHANNEL, ~unread)


def _delivery_view(row: ChannelWakeDeliveryModel, channel_acknowledged: bool) -> WakeDelivery:
    return row.to_pydantic().model_copy(update={"channel_acknowledged": channel_acknowledged})


class CodexHint(NamedTuple):
    """Fields of one claimed pointer and the current name for its ACK."""

    channel: str
    wake_id: str
    count: int
    reader: str
    project_id: str


class WakePushStore:
    """Rows of the two wake push tables in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    # ------------------------------------------------------------ bindings

    async def record_read(self, project_id: str | None, channel: str, session_id: str, harness: HarnessId,
                          at: datetime, *, now: datetime, delivery_sources: frozenset[str]) -> None:
        """Record that the session read the channel, preserving direct pushes' delivery stages.

        ``project_id`` None: a read of the channel in every project (channel_read takes
        no project), recorded in each project the session was attempted on there.
        """
        rows = and_(_ROW.target_session_id == session_id, _ROW.channel == channel)
        if project_id is not None:
            rows = and_(rows, _ROW.project_id == project_id)
        async with get_session(self._db_url) as session:
            await begin_write(session)
            projects = [project_id] if project_id is not None else list(
                (await session.execute(select(_ROW.project_id).where(rows).distinct())).scalars())
            for project in projects:
                await self._upsert_read(session, project, channel, session_id, harness, at, now)
            keep_stage = or_(_confirms_delivery(delivery_sources), _POINTER, _ROW.stage == WakeStage.DELIVERED.value)
            await session.execute(update(_ROW).where(
                rows, _ROW.stage.in_(_WRITTEN), _ROW.read_at.is_(None), _ROW.transport_at <= at,
            ).values(read_at=at, stage=case((keep_stage, _ROW.stage), else_=WakeStage.READ_CONFIRMED.value)))

    async def binding(self, project_id: str, channel: str, session_id: str) -> WakeBinding | None:
        query = select(_BIND).where(_BIND.project_id == project_id, _BIND.channel == channel,
                                    _BIND.session_id == session_id)
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).scalars().first()
            return row.to_pydantic() if row is not None else None

    @staticmethod
    async def _upsert_read(session: AsyncSession, project_id: str, channel: str, session_id: str,
                           harness: HarnessId, at: datetime, now: datetime) -> None:
        """Record the read without moving its timestamp backward on replay."""
        insert = sqlite_insert(_BIND).values(project_id=project_id, channel=channel, session_id=session_id,
                                             harness=harness.value, updated_at=now, read_at=at)
        recorded = insert.excluded.read_at
        await session.execute(insert.on_conflict_do_update(
            index_elements=["project_id", "channel", "session_id"],
            set_={"updated_at": now, "read_at": func.max(func.coalesce(_BIND.read_at, recorded), recorded)},
        ))

    # ------------------------------------------------------------ ledger

    async def record(self, row: WakeDelivery) -> bool:
        """Write a decided row; False when the message's mention has one already."""
        async with get_session(self._db_url) as session:
            return bool(await _insert_rows(session, [row], {}))

    async def reserve_codex(self, rows: list[WakeDelivery], *,
                            queue_check: Callable[[str, str], Awaitable[bool | None]] | None = None,
                            ) -> tuple[list[str], str | None]:
        """Reserve aliases, accepting positive native evidence for a released queue root."""
        if not rows:
            return [], None
        request = rows[0]
        query = _latest_codex_root(request.project_id, request.message_source, request.target_session_id).add_columns(
            _codex_root_accepts_merge(request.decided_at),
        )
        window = request.target_window_id
        candidate = None
        if queue_check is not None and window:
            async with get_session(self._db_url) as session:
                candidate = _released_queue_root((await session.execute(query)).tuples().one_or_none(), window)
        if candidate is None:
            async with get_session(self._db_url) as session:
                await begin_write(session)
                found = (await session.execute(query)).tuples().one_or_none()
                # An ACK or the first write can change the answer since our read.
                candidate = _released_queue_root(found, window) if queue_check is not None else None
                if candidate is None:
                    root = found[0] if found is not None and found[1] else None
                    return await _reserve_codex_rows(session, rows, root)

        # No OS transaction is open during the single native observation.
        assert queue_check is not None
        queued = await queue_check(candidate.queue_item_id, candidate.wake_id)
        async with get_session(self._db_url) as session:
            await begin_write(session)
            found = (await session.execute(query)).tuples().one_or_none()
            same_queue_root = queued is True and candidate == _released_queue_root(found, window)
            root = found[0] if found is not None and (found[1] or same_queue_root) else None
            return await _reserve_codex_rows(session, rows, root)

    async def acknowledged_queues(self, project: str, thread: str, *, channel: str = "",
                                  wake_id: str = "", intake: bool = False) -> list[WakeDelivery]:
        """Check one receipt, one channel ACK, or the entire recovered thread.

        A native intake can beat a delete reply, so it also checks closed groups
        for which withdrawal was never confirmed.
        """
        query = select(_ROW).where(*_withdrawable(project, thread, intake=intake))
        if wake_id:
            query = query.where(_ROW.codex_wake_id == wake_id)
        elif channel:
            member = aliased(_ROW)
            query = query.where(select(1).where(
                _codex_group_matches(member, _ROW), member.channel == channel,
            ).correlate(_ROW).exists())
        async with get_session(self._db_url) as session:
            return [row.to_pydantic() for row in await session.scalars(query)]

    async def claim_acknowledged_queue(self, row: WakeDelivery, *, intake: bool = False) -> bool:
        """Close the group to new merges before submitting a native deletion.

        A reservation can finish while the queue is being inspected. Recheck
        every member under the same write lock used to reserve new mentions.
        No RPC runs with this transaction open.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            current = await session.scalar(select(_ROW.id).where(
                *_withdrawable(row.project_id, row.target_session_id, intake=intake), _ROW.id == row.id,
                _ROW.codex_wake_id == row.codex_wake_id, _ROW.queue_item_id == row.queue_item_id,
                _ROW.target_window_id == row.target_window_id,
            ))
            if not current:
                return False
            await session.execute(update(_ROW).where(
                *_same_submission(row), _ROW.stage.in_((WakeStage.WRITTEN, WakeStage.READ_CONFIRMED)),
            ).values(stage=WakeStage.READ_CONFIRMED, read_at=func.coalesce(_ROW.read_at, utc_now()),
                     detail=CODEX_SKIP_REQUESTED if intake else _ROW.detail))
            return True

    async def record_withdrawn(self, row: WakeDelivery) -> None:
        """Only an affirmative native response proves removal."""
        async with get_session(self._db_url) as session:
            await session.execute(update(_ROW).where(
                *_same_submission(row), _ROW.stage == WakeStage.READ_CONFIRMED, _ROW.turn_at.is_(None),
            ).values(detail=CODEX_WITHDRAWN))

    async def claim_codex_hint(self, project_id: str | None, session_id: str, *, now: datetime,
                              window_id: str) -> CodexHint | None:
        """Claim a tool hint for the unread additions to a trusted standalone window's pending group."""
        if project_id == "" or not session_id or not window_id:
            return None
        key = (self._db_url, project_id, session_id, window_id)
        if key in _HINT_IN_FLIGHT:
            return None
        _HINT_IN_FLIGHT.add(key)
        try:
            deadline = asyncio.get_running_loop().time() + _HINT_QUERY_TIMEOUT_S
            project = project_id if project_id is not None else _codex_hint_project(session_id)
            root = _codex_hint_root(project, session_id, window_id, now=now)
            wake_key = select(root.c.codex_wake_id).scalar_subquery()
            pending = _pending_codex_hint_ids(project, session_id, window_id, wake_key)
            # Check for real work before taking the database's write lock.
            async with asyncio.timeout_at(deadline), get_session(self._db_url) as session:
                if await session.scalar(pending.limit(1)) is None:
                    return None
            claim = update(_ROW).where(_ROW.id.in_(pending)).values(codex_hint_pending=False).returning(_ROW.message_id)
            async with get_session(self._db_url) as session:
                async with asyncio.timeout_at(deadline):
                    await begin_write(session, wait_s=_HINT_LOCK_WAIT_S)
                # The root may predate a rename. Read its owner's current name
                # in the claim transaction, leaving the hint pending if missing.
                address = await _hint_address(session, root, session_id)
                if address is None:
                    return None
                claimed = set(await session.scalars(claim))
                if claimed:
                    return CodexHint(address.channel, address.codex_wake_id, len(claimed),
                                     address.name, address.project_id)
        except (SQLAlchemyError, TimeoutError) as exc:
            logger.debug("Optional Codex tool hint unavailable (%s)", type(exc).__name__)
        finally:
            _HINT_IN_FLIGHT.discard(key)
        return None

    async def queued_reminder(self, row_id: str, window_id: str) -> bool:
        """Only a merged, durably queued reminder in that window can wake the native head."""
        queued = select(*_codex_group_fields(_ROW)).where(
            _ROW.id == row_id, _CODEX, _ROW.merged_into.is_not(None), _ROW.target_window_id == window_id,
            _ROW.stage == WakeStage.WRITTEN, _ROW.turn_at.is_(None), _ROW.queue_item_id.is_not(None),
            _ROW.codex_route.in_(("queue", "resume")), _ROW.reason == "",
        ).cte("queued_reminder")
        active = _pending_codex_root(
            queued.c.project_id, queued.c.message_source, queued.c.target_session_id, now=utc_now(),
        ).with_only_columns(_ROW.codex_wake_id).scalar_subquery()
        query = select(queued.c.codex_wake_id).where(queued.c.codex_wake_id == active)
        async with get_session(self._db_url) as session:
            return await session.scalar(query) is not None

    async def queued_orca_pointer(self, row_id: str, window_id: str) -> WakeDelivery | None:
        """The latest still-unread standalone pointer covering this newly merged mention."""
        async with get_session(self._db_url) as session:
            member = await session.get(_ROW, row_id)
            if (member is None or not member.merged_into or member.target_window_id != window_id
                    or member.message_source != _CHANNEL or member.codex_hint_pending is None
                    or member.codex_route != "queue_only" or not member.codex_wake_id):
                return None
            # Reservation already required native evidence for an expired group. Its
            # original ten-minute deadline must not veto this new mention again.
            root = await session.scalar(_latest_codex_root(
                member.project_id, member.message_source, member.target_session_id,
            ).where(
                _ROW.message_id == member.merged_into, _ROW.codex_wake_id == member.codex_wake_id,
                _ROW.target_window_id == window_id, _ROW.codex_route == "queue_only",
                _ROW.stage == WakeStage.WRITTEN, _ROW.turn_at.is_(None), ~_codex_group_acknowledged(),
            ))
            return root.to_pydantic() if root is not None else None

    async def record_queue_resume(self, row_id: str) -> None:
        """A later mention started the head. Preserve the original enqueue and any late intake."""
        group = aliased(_ROW)
        key = select(*_codex_group_fields(group)).where(group.id == row_id, group.merged_into.is_not(None))
        async with get_session(self._db_url) as session:
            await session.execute(update(_ROW).where(
                _CODEX, tuple_(*_codex_group_fields(_ROW)).in_(key), _ROW.stage == WakeStage.WRITTEN,
            ).values(codex_route="resume", target_idle=False))

    async def finish_many(self, row_ids: list[str], stage: WakeStage, *, reason: str = "", detail: str = "",
                          at: datetime, target_idle: bool | None = None, body_sent: bool | None = None,
                          queue_item_id: str | None = None, codex_route: str = "") -> None:
        """Store one transport's outcome for all the mentions it carried in one write."""
        group = aliased(_ROW)
        groups = select(*_codex_group_fields(group)).where(group.id.in_(row_ids), group.codex_route != "")
        addressed = or_(_ROW.id.in_(row_ids), and_(_POINTER, tuple_(*_codex_group_fields(_ROW)).in_(groups)))
        route = case((_POINTER, codex_route), else_=_ROW.codex_route) if codex_route else _ROW.codex_route
        async with get_session(self._db_url) as session:
            await session.execute(update(_ROW).where(addressed, _ROW.stage != WakeStage.DELIVERED).values(
                stage=stage.value, reason=reason, detail=_detail(reason, detail),
                transport_at=at if stage != WakeStage.SKIPPED else None,
                target_idle=target_idle, queue_item_id=queue_item_id, codex_route=route,
                body_sent=case((_POINTER, False), else_=body_sent if stage == WakeStage.WRITTEN else None),
            ))
            # A fast target can report its prompt before the CLI returns.
            if queue_item_id or codex_route:
                await session.execute(update(_ROW).where(
                    addressed, _ROW.stage == WakeStage.DELIVERED, _CODEX,
                    or_(_POINTER, bool(queue_item_id)),
                ).values(codex_route=route, queue_item_id=func.coalesce(queue_item_id, _ROW.queue_item_id),
                         target_idle=case((_POINTER, func.coalesce(target_idle, _ROW.target_idle)),
                                          else_=_ROW.target_idle)))

    @staticmethod
    async def confirm_codex_prompt(session: AsyncSession, session_id: str, wake_id: str, at: datetime,
                                  delivery_sources: frozenset[str], *, project_id: str,
                                  ) -> tuple[set[tuple[str, str, str]], tuple[str, str, int] | None]:
        """Confirm the prompt and count the newly confirmed unread messages in its local reminder."""
        confirmed = await _mark_codex_input(session, session_id, wake_id, at, delivery_sources, project_id=project_id)
        bodies = {(row.project_id, row.channel, row.mention) for row in confirmed if row.project_id and row.body_sent}
        roots = {
            (row.project_id, row.channel, row.message_id) for row in confirmed
            if row.message_source == _CHANNEL and row.merged_into is None and not row.body_sent
            and row.project_id and row.channel
        }
        if len(roots) != 1:
            return bodies, None
        (project, channel, _), = roots
        unread = await _count_codex_prompt_unread(session, project, session_id, wake_id, at)
        return bodies, (project, channel, unread)

    async def last_attempt(self, session_id: str, project_id: str, channel: str) -> datetime | None:
        """When the legacy delivery policy last attempted a push to this session on the channel."""
        query = select(func.max(_ROW.reserved_at)).where(
            _ROW.target_session_id == session_id, _ROW.project_id == project_id, _ROW.channel == channel,
            _COUNTED, ~_POINTER,
        )
        async with get_session(self._db_url) as session:
            return (await session.execute(query)).scalar_one()

    async def unturned_write(self, session_id: str) -> bool:
        """Whether a legacy write to the session has seen no turn since."""
        query = select(_ROW.id).where(_ROW.target_session_id == session_id, _ROW.stage.in_(_WRITTEN),
                                      _ROW.turn_at.is_(None), ~_POINTER).limit(1)
        async with get_session(self._db_url) as session:
            return (await session.execute(query)).first() is not None

    async def record_turn(self, session_id: str, at: datetime, *, observed_within_s: float,
                          delivery_sources: frozenset[str], session: AsyncSession | None = None,
                          ) -> set[tuple[str, str, str]]:
        """Record the first turn after each write, returning newly delivered mentions.

        A supplied session shares the caller's transaction with its subsequent watermark updates.
        """
        since = at - timedelta(seconds=observed_within_s)
        if session is not None:
            return await self._record_turn_in(session, session_id, at, since, delivery_sources)
        async with get_session(self._db_url) as own_session:
            return await self._record_turn_in(own_session, session_id, at, since, delivery_sources)

    @staticmethod
    async def _record_turn_in(session: AsyncSession, session_id: str, at: datetime, since: datetime,
                              delivery_sources: frozenset[str]) -> set[tuple[str, str, str]]:
        direct = _confirms_delivery(delivery_sources)
        # A manual Codex prompt can leave every queued message untouched.
        pending = and_(_ROW.target_session_id == session_id, _ROW.stage.in_(_WRITTEN), _ROW.turn_at.is_(None),
                       _ROW.transport_at <= at, ~_POINTER, ~and_(_CODEX, direct))
        timely = _ROW.transport_at >= since
        written = _ROW.stage == WakeStage.WRITTEN.value
        eligible = or_(timely, _ROW.target_idle.is_(False))
        # The first UPDATE takes SQLite's write lock before any cursor reads or writes.
        delivered = await session.execute(update(_ROW).where(
            pending, written, direct, eligible,
        ).values(turn_at=at, stage=WakeStage.DELIVERED.value).returning(_ROW.project_id, _ROW.channel, _ROW.mention))
        legacy_effect = and_(written, ~direct, timely)
        await session.execute(update(_ROW).where(pending).values(
            turn_at=at, stage=case((legacy_effect, WakeStage.OBSERVED_TURN.value), else_=_ROW.stage),
        ))
        return {(project_id, channel, mention) for project_id, channel, mention in delivered}

    async def rows(self, *, project_id: str = "", message_id: str = "", session_id: str = "",
                   since: datetime | None = None, limit: int) -> tuple[list[WakeDelivery], int]:
        """The newest rows (of a project, a message, a target session, since a time) and how many match."""
        where = _scope(project_id, since)
        if message_id:
            where.append(_ROW.message_id == message_id)
        if session_id:
            where.append(_ROW.target_session_id == session_id)
        query = select(_ROW, _channel_acknowledged()).where(*where).order_by(
            _ROW.decided_at.desc(), _ROW.id,
        ).limit(limit)
        async with get_session(self._db_url) as session:
            total = int((await session.execute(select(func.count()).select_from(_ROW).where(*where))).scalar_one())
            found = await session.execute(query)
            return [_delivery_view(row, acknowledged) for row, acknowledged in found], total

    async def codex_wakes(self, project_id: str, sources: frozenset[str], *, message_id: str = "",
                          session_id: str = "", limit: int, offset: int = 0, sender_session_id: str = "",
                          overdue_at: datetime | None = None, live_threads: frozenset[str] | None = None,
                          open_windows: frozenset[str] = frozenset()) -> tuple[list[WakeDelivery], int]:
        """Filter before counting and paging. Explicit message lookups include closed windows."""
        filters: list[ColumnElement[bool]] = []
        acknowledged = _channel_acknowledged()
        if sender_session_id:
            filters.append(_ROW.sender_session_id == sender_session_id)
        if session_id:
            filters.append(_ROW.target_session_id == session_id)
        if message_id:
            filters.append(_ROW.message_id == message_id)
        else:
            filters.extend(_codex_pending_filters(acknowledged, overdue_at, live_threads, open_windows))
        ids = _codex_submission_ids(project_id, sources, filters)
        total = select(func.count().label("total")).select_from(ids).subquery()
        oldest = _codex_wake_started_at()
        page = select(_ROW.id, oldest.label("oldest")).join(ids, _ROW.id == ids.c.id).order_by(
            oldest, _ROW.id,
        ).offset(offset).limit(limit).subquery()
        # One statement reads the total and page from the same cursor snapshot.
        query = select(_ROW, acknowledged, total.c.total).select_from(total).outerjoin(
            page, true(),
        ).outerjoin(_ROW, _ROW.id == page.c.id).order_by(page.c.oldest, page.c.id)
        async with get_session(self._db_url) as session:
            result = (await session.execute(query)).all()
            return [_delivery_view(row, ack) for row, ack, _ in result if row is not None], result[0].total

    async def codex_recipient_backlogs(
        self, project_id: str, sources: frozenset[str], session_ids: list[str], *, now: datetime,
        live_threads: frozenset[str] | None, open_windows: frozenset[str],
    ) -> dict[str, tuple[int, datetime]]:
        """Count pending submissions and find the earliest start for each requested Codex session."""
        if not session_ids:
            return {}
        filters = _codex_pending_filters(
            _channel_acknowledged(), now - _CODEX_CONFIRMATION_TIMEOUT, live_threads, open_windows,
        )
        filters.append(_ROW.target_session_id.in_(session_ids))
        ids = _codex_submission_ids(project_id, sources, filters)
        query = select(
            _ROW.target_session_id, func.count(), func.min(_codex_wake_started_at()),
        ).join(ids, _ROW.id == ids.c.id).group_by(_ROW.target_session_id)
        async with get_session(self._db_url) as session:
            return {sid: (count, started_at) for sid, count, started_at in await session.execute(query)}

    async def outcomes(self, *, project_id: str = "", since: datetime | None = None,
                       harness: HarnessId | None = None) -> list[tuple[str, str, str, int]]:
        """(target host, stage, reason, rows) counted over the matching rows."""
        where = _scope(project_id, since)
        if harness is not None:
            where.append(_ROW.target_harness == harness.value)
        query = select(_ROW.target_harness, _ROW.stage, _ROW.reason, func.count()).where(*where).group_by(
            _ROW.target_harness, _ROW.stage, _ROW.reason)
        async with get_session(self._db_url) as session:
            return [(h or "", stage, reason or "", int(n)) for h, stage, reason, n in await session.execute(query)]

    async def without_news(self, *, since: datetime, before: datetime, delivery_sources: frozenset[str],
                           ) -> list[tuple[str, str, int]]:
        """(target host, stage, rows) of the rows since a time that read as unknown at ``before``:
        written with no turn or read since, or attempted, from before it."""
        busy_cc = and_(_confirms_delivery(delivery_sources), _CC, _ROW.target_idle.is_(False))
        stale = or_(and_(_written_without_news(before), ~busy_cc),
                    and_(_ROW.stage == WakeStage.ATTEMPTED.value, _ROW.reserved_at < before))
        query = select(_ROW.target_harness, _ROW.stage, func.count()).where(
            _ROW.decided_at >= since, stale).group_by(_ROW.target_harness, _ROW.stage)
        async with get_session(self._db_url) as session:
            return [(h or "", stage, int(n)) for h, stage, n in await session.execute(query)]

    async def since_last_effect(self, harness: HarnessId, *, legacy_before: datetime, idle_before: datetime,
                                codex_before: datetime, delivery_sources: frozenset[str], threshold: int,
                                ) -> tuple[bool, int, WakeDelivery | None, WakeDelivery | None]:
        """Return the last effect flag, misses and oldest qualifying notices.

        Unknown Codex state has a separate threshold and never counts as idle.
        """
        host = _ROW.target_harness == harness.value
        direct = _confirms_delivery(delivery_sources)
        # An idle CC row remains written when its first turn was late. A read of the
        # channel can show the user saw the message, but cannot establish a timely wake.
        cc_miss = and_(_CC, _ROW.stage == WakeStage.WRITTEN.value, _ROW.target_idle.is_(True),
                       _ROW.transport_at < idle_before)
        codex_miss = and_(_CODEX, _ROW.stage == WakeStage.WRITTEN.value, _ROW.codex_wake_id.is_not(None),
                          or_(direct, _POINTER), _ROW.turn_at.is_(None), _ROW.transport_at <= codex_before)
        missed = or_(and_(direct, cc_miss), and_(codex_miss, _ROW.target_idle.is_(True)),
                     and_(~direct, ~_POINTER, _written_without_news(legacy_before)))
        uncertain = and_(codex_miss, _ROW.target_idle.is_(None))
        effect_time = case((_ROW.stage == WakeStage.DELIVERED.value, _ROW.turn_at),
                           else_=func.coalesce(_ROW.read_at, _ROW.turn_at))
        async with get_session(self._db_url) as session:
            effect_at = (await session.execute(select(func.max(effect_time)).where(
                host, _ROW.stage.in_(_EFFECT)))).scalar_one()
            since = and_(host, _ROW.stage.in_(_WRITTEN))
            if effect_at is not None:
                since = and_(since, _ROW.transport_at > effect_at)
            async def streak(condition):
                # One physical write may cover aliases and several messages.
                attempts = select(
                    _ROW.project_id, _ROW.message_source, _submission_message_id(), _ROW.target_session_id,
                    case((_POINTER, _ROW.codex_wake_id)),
                ).where(
                    since, condition,
                ).distinct().subquery()
                count = await session.scalar(select(func.count()).select_from(attempts))
                if count < threshold:
                    return count, None
                # Retain the Claude Code notice key even if an earlier write was busy.
                anchor = since if harness == HarnessId.CLAUDE_CODE else and_(since, condition)
                oldest = await session.scalar(select(_ROW).where(anchor).order_by(
                    _ROW.transport_at, _ROW.merged_into.is_not(None), _ROW.id).limit(1))
                return count, oldest.to_pydantic() if oldest else None

            misses, oldest = await streak(missed)
            uncertain_oldest = None
            if harness == HarnessId.CODEX and misses < threshold:
                _, uncertain_oldest = await streak(uncertain)
            return effect_at is not None, misses, oldest, uncertain_oldest


def _scope(project_id: str, since: datetime | None) -> list:
    where = []
    if project_id:
        where.append(_ROW.project_id == project_id)
    if since is not None:
        where.append(_ROW.decided_at >= since)
    return where


def _withdrawable(project: str, thread: str, *, intake: bool = False):
    eligible = _ROW.stage == WakeStage.WRITTEN
    if intake:
        eligible = or_(eligible, and_(_ROW.stage == WakeStage.READ_CONFIRMED,
                                      _ROW.detail.not_in((CODEX_WITHDRAWN, CODEX_SKIP_REQUESTED))))
    return (
        _CODEX, _ROW.project_id == project, _ROW.message_source == _CHANNEL, _ROW.target_session_id == thread,
        _ROW.merged_into.is_(None), eligible, _ROW.turn_at.is_(None),
        _ROW.body_sent.is_(False), _ROW.codex_route.in_(_QUEUE_ROUTES), _ROW.transport_at.is_not(None),
        _ROW.queue_item_id.is_not(None), _ROW.codex_wake_id.is_not(None), _ROW.target_window_id.is_not(None),
        _codex_group_acknowledged(),
    )


def _same_submission(row: WakeDelivery):
    return (
        _CODEX, _ROW.project_id == row.project_id, _ROW.message_source == _CHANNEL,
        _ROW.target_session_id == row.target_session_id, _ROW.codex_wake_id == row.codex_wake_id,
        _ROW.queue_item_id == row.queue_item_id,
    )


def _latest_codex_root(project: str | ColumnElement[str], source: str | ColumnElement[str],
                       session_id: str | ColumnElement[str]):
    # Once a replacement exists, a delayed transport outcome for an older root
    # cannot bring it back. SQLite rowid follows reservation order even when
    # two requests reach the ledger in a different order than they started.
    rowid = literal_column(f"{_ROW.__tablename__}.rowid")
    latest = select(func.max(rowid)).where(
        _CODEX, _ROW.project_id == project, _ROW.message_source == source,
        _ROW.target_session_id == session_id, _POINTER,
        _ROW.merged_into.is_(None), _ROW.codex_wake_id.is_not(None),
    ).correlate(None)
    return select(_ROW).where(rowid == latest.scalar_subquery())


def _codex_root_accepts_merge(now: datetime):
    # An in-flight reservation keeps its original grace period. Once we know the
    # transport's outcome, use the same age anchor as the sender's wake receipt.
    unfinished = and_(
        _ROW.stage == WakeStage.ATTEMPTED, _ROW.codex_route == "pending",
        _ROW.transport_at.is_(None), _ROW.reason == "",
    )
    anchor = func.coalesce(_ROW.transport_at, _ROW.reserved_at, _ROW.decided_at)
    within_deadline = case(
        (unfinished, anchor > now - CODEX_RESERVATION_TIMEOUT),
        else_=anchor > now - _CODEX_CONFIRMATION_TIMEOUT,
    )
    return and_(
        _ROW.turn_at.is_(None),
        _ROW.stage.in_((WakeStage.ATTEMPTED, WakeStage.WRITTEN)),
        within_deadline, ~_codex_group_acknowledged(),
    )


def _pending_codex_root(project: str | ColumnElement[str], source: str | ColumnElement[str],
                        session_id: str | ColumnElement[str], *, now: datetime):
    return _latest_codex_root(project, source, session_id).where(_codex_root_accepts_merge(now))


def _released_queue_root(found: tuple[ChannelWakeDeliveryModel, bool] | None,
                         window: str | None) -> _QueuedCodexRoot | None:
    if found is None or found[1] or not window:
        return None
    root, _ = found
    if (root.target_window_id != window or root.stage != WakeStage.WRITTEN or root.turn_at is not None
            or root.transport_at is None or root.codex_route not in _QUEUE_ROUTES):
        return None
    item_id, wake_id = root.queue_item_id, root.codex_wake_id
    if not item_id or not wake_id or not all(is_full_uuid(id_) and id_.lower() == id_ for id_ in (item_id, wake_id)):
        return None
    return _QueuedCodexRoot(root.id, item_id, wake_id)


def _codex_hint_project(session_id: str):
    identity = ChannelSessionIdentityModel
    return select(identity.project_id).where(
        identity.session_id == session_id, identity.harness == HarnessId.CODEX, identity.project_id != "",
    ).scalar_subquery()


def _codex_hint_root(project: str | ColumnElement[str], session_id: str, window_id: str, *, now: datetime):
    root = _pending_codex_root(project, _CHANNEL, session_id, now=now).with_only_columns(
        _ROW.project_id, _ROW.channel, _ROW.codex_wake_id, _ROW.codex_hint_pending,
        _ROW.target_window_id, _ROW.codex_route,
    ).subquery()
    return select(root.c.project_id, root.c.channel, root.c.codex_wake_id).where(
        root.c.codex_hint_pending.is_not(None), root.c.target_window_id == window_id,
        root.c.codex_route.in_(_HINT_ROUTES),
    ).subquery()


async def _hint_address(session: AsyncSession, root, session_id: str):
    name = ChannelSessionNameModel
    query = select(root.c.channel, root.c.codex_wake_id, root.c.project_id, name.name).select_from(root).join(
        name, name.project_id == root.c.project_id,
    ).where(
        name.session_id == session_id, name.kind.in_((BASE, DECLARED)),
    ).order_by((name.kind == DECLARED).desc()).limit(1)
    return (await session.execute(query)).first()


def _pending_codex_hint_ids(project: str | ColumnElement[str], session_id: str, window_id: str,
                            wake_id: ColumnElement[str]):
    alias = aliased(_ROW)
    # An alias reserved later for the same message is part of the first hint.
    already_hinted = select(1).where(
        alias.message_source == _ROW.message_source, alias.message_id == _ROW.message_id,
        alias.project_id == _ROW.project_id, alias.target_session_id == _ROW.target_session_id,
        alias.codex_wake_id == _ROW.codex_wake_id, alias.codex_hint_pending.is_(False),
    ).correlate(_ROW).exists()
    message = ChannelMessageModel
    return select(_ROW.id).join(message, message.id == _ROW.message_id).where(
        _CODEX, _ROW.codex_hint_pending.is_(True), _ROW.project_id == project, _ROW.target_session_id == session_id,
        _ROW.target_window_id == window_id, _ROW.message_source == _CHANNEL, _ROW.codex_wake_id == wake_id,
        message.project_id == _ROW.project_id, message.channel == _ROW.channel,
        ~already_hinted, ~_channel_acknowledged(),
    )


def _codex_group_fields(row):
    return row.project_id, row.message_source, row.target_session_id, row.codex_wake_id


def _codex_group_matches(member, row):
    return and_(
        member.target_harness == HarnessId.CODEX,
        tuple_(*_codex_group_fields(member)) == tuple_(*_codex_group_fields(row)),
    )


async def _mark_codex_input(session: AsyncSession, session_id: str, wake_id: str, at: datetime,
                            delivery_sources: frozenset[str], *, project_id: str):
    root = aliased(_ROW)
    root_precedes_hook = select(1).where(
        _codex_group_matches(root, _ROW), root.codex_route != "", root.merged_into.is_(None), root.reserved_at <= at,
    ).correlate(_ROW).exists()
    addressed = (
        _CODEX, _ROW.target_session_id == session_id, _ROW.codex_wake_id == wake_id,
        _ROW.message_source.in_(sorted(delivery_sources)),
    )
    if project_id == "":
        # A historical hook can omit project context. The recorded match must be unambiguous.
        projects = select(func.count(func.distinct(_ROW.project_id))).where(*addressed).correlate(None)
        scope = projects.scalar_subquery() == 1
    else:
        scope = _ROW.project_id == project_id
    confirmed = await session.execute(update(_ROW).where(
        *addressed, scope,
        or_(and_(_POINTER, root_precedes_hook), and_(~_POINTER, _ROW.reserved_at <= at)),
        or_(_ROW.stage.in_((WakeStage.ATTEMPTED, WakeStage.WRITTEN, WakeStage.FAILED)),
            and_(_POINTER, _ROW.stage == WakeStage.READ_CONFIRMED,
                 _ROW.detail.not_in((CODEX_WITHDRAWN, CODEX_SKIP_REQUESTED)))),
    ).values(stage=WakeStage.DELIVERED, turn_at=at, body_sent=~_POINTER, reason="",
             transport_at=func.coalesce(_ROW.transport_at, at)).returning(
                 _ROW.project_id, _ROW.channel, _ROW.mention, _ROW.body_sent,
                 _ROW.message_source, _ROW.message_id, _ROW.merged_into,
             ))
    return confirmed.all()


async def _count_codex_prompt_unread(session: AsyncSession, project: str, session_id: str, wake_id: str,
                                    at: datetime) -> int:
    message = ChannelMessageModel
    count = select(func.count(func.distinct(_ROW.message_id))).select_from(_ROW).join(
        message, and_(message.id == _ROW.message_id, message.project_id == _ROW.project_id,
                      message.channel == _ROW.channel),
    ).where(
        _CODEX, _POINTER, _ROW.project_id == project, _ROW.message_source == _CHANNEL,
        _ROW.target_session_id == session_id, _ROW.codex_wake_id == wake_id,
        _ROW.stage == WakeStage.DELIVERED, _ROW.turn_at == at, ~_channel_acknowledged(),
    )
    return (await session.execute(count)).scalar_one()


def _submission_message_id():
    return func.coalesce(_ROW.merged_into, _ROW.message_id)


def _codex_pending_filters(
    acknowledged: ColumnElement[bool], overdue_at: datetime | None, live_threads: frozenset[str] | None,
    open_windows: frozenset[str],
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = [
        _ROW.stage.in_((WakeStage.WRITTEN, WakeStage.ATTEMPTED)),
        _ROW.codex_wake_id.is_not(None),
        ~acknowledged,
    ]
    if overdue_at is not None and live_threads is not None:
        filters.append(or_(
            _ROW.stage != WakeStage.WRITTEN, _ROW.transport_at.is_(None), _ROW.transport_at > overdue_at,
            _ROW.target_session_id.in_(live_threads), _ROW.target_window_id.in_(open_windows),
        ))
    return filters


def _codex_submission_ids(project_id: str, sources: frozenset[str], filters: Iterable[ColumnElement[bool]]):
    # Refusals have no physical submission. Keep their separate reasons on lookup.
    group = case((_ROW.stage == WakeStage.SKIPPED, _ROW.id),
                 else_=func.coalesce(_ROW.codex_wake_id, _ROW.message_id))
    # Prefer an eligible root. A sender-scoped page can only show its own members.
    representative = func.coalesce(func.min(case((_ROW.merged_into.is_(None), _ROW.id))), func.min(_ROW.id))
    return select(representative.label("id")).where(
        _CODEX, _ROW.project_id == project_id, _ROW.message_source.in_(sorted(sources)), *filters,
    ).group_by(
        _ROW.target_session_id, _ROW.message_source, _submission_message_id(), group,
    ).cte("submission_ids")


def _codex_wake_started_at():
    return func.coalesce(_ROW.transport_at, _ROW.reserved_at, _ROW.decided_at)


async def _insert_rows(session: AsyncSession, rows: list[WakeDelivery], shared: dict) -> list[str]:
    insert = sqlite_insert(_ROW).values([_values(row) | shared for row in rows])
    inserted = await session.scalars(insert.on_conflict_do_nothing(
        index_elements=["message_source", "message_id", "mention"],
    ).returning(_ROW.id))
    return list(inserted)


async def _reserve_codex_rows(session: AsyncSession, rows: list[WakeDelivery],
                              root: ChannelWakeDeliveryModel | None) -> tuple[list[str], str | None]:
    if root is None:
        return await _insert_rows(session, rows, {"codex_route": "pending", "body_sent": False}), None
    shared = {
        "codex_route": root.codex_route, "codex_wake_id": root.codex_wake_id,
        "merged_into": root.message_id,
        "stage": root.stage, "reason": root.reason, "transport_at": root.transport_at,
        "target_idle": root.target_idle, "target_window_id": root.target_window_id,
        "queue_item_id": root.queue_item_id, "body_sent": False, "detail": root.detail,
    }
    if root.codex_hint_pending is None or root.target_window_id != rows[0].target_window_id:
        shared["codex_hint_pending"] = None
    return await _insert_rows(session, rows, shared), root.message_id


def _detail(reason: str, detail: str) -> str:
    # A home conflict records two locally observed paths, never command output.
    if reason == WakeReason.CODEX_HOME_CONFLICT:
        return detail
    return detail[:DETAIL_MAX_CHARS]


def _values(row: WakeDelivery) -> dict:
    return {
        "id": row.id, "message_id": row.message_id, "message_source": row.message_source,
        "project_id": row.project_id, "channel": row.channel, "mention": row.mention, "kind": row.kind,
        "sender": row.sender, "target_harness": row.target_harness, "target_session_id": row.target_session_id,
        "level": row.level, "stage": row.stage, "reason": row.reason, "decided_at": row.decided_at,
        "reserved_at": row.reserved_at, "transport_at": row.transport_at, "target_idle": row.target_idle,
        "body_sent": False if row.codex_route else row.body_sent,
        "sender_session_id": row.sender_session_id, "target_window_id": row.target_window_id,
        "codex_wake_id": row.codex_wake_id, "queue_item_id": row.queue_item_id,
        "codex_hint_pending": row.codex_hint_pending,
        "codex_route": row.codex_route, "merged_into": row.merged_into,
        "turn_at": row.turn_at, "read_at": row.read_at, "detail": _detail(row.reason, row.detail),
    }

