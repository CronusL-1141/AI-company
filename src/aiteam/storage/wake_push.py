"""Wake push rows: what sessions did on channels, and the ledger of pushes (two local tables).

* ``channel_wake_bindings``: per (project, channel, session) the latest checked send
  (taking the conversation over) and the latest read;
* ``channel_wake_deliveries``: the ledger, one row per mention of a message.

The rules (who is addressed, what is merged or held back) live in
``aiteam.api.wake_push``; this module reads rows and runs the writes those rules
decide. A row counts as an attempt (merging) from its reservation on, whatever
the transport made of it, unless nothing was sent after all (stage ``skipped``:
the switch went off before the transport, or the transport refused).

Nothing here touches read watermarks (machine check I26, item 7).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, or_, select, true, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import (
    ChannelMessageModel,
    ChannelWakeBindingModel,
    ChannelWakeDeliveryModel,
)
from aiteam.storage.repository import channel_cursor_covers_mention
from aiteam.types import WAKE_MESSAGE_TABLE, HarnessId, WakeBinding, WakeDelivery, WakeSource, WakeStage

# A transport's failure detail as the ledger keeps it; transports cut it to this length too.
DETAIL_MAX_CHARS = 200
_BIND = ChannelWakeBindingModel
_ROW = ChannelWakeDeliveryModel
_EFFECT = (WakeStage.DELIVERED.value, WakeStage.OBSERVED_TURN.value, WakeStage.READ_CONFIRMED.value)
_WRITTEN = (WakeStage.WRITTEN.value, *_EFFECT)
_CC = _ROW.target_harness == HarnessId.CLAUDE_CODE.value
_CODEX = _ROW.target_harness == HarnessId.CODEX.value
_COUNTED = and_(_ROW.reserved_at.is_not(None), _ROW.stage != WakeStage.SKIPPED.value)


def _written_without_news(before: datetime):
    """A write from before ``before`` with neither a turn nor a read recorded since (one that reads as unknown)."""
    return and_(_ROW.stage == WakeStage.WRITTEN.value, _ROW.transport_at < before,
                _ROW.turn_at.is_(None), _ROW.read_at.is_(None))


def _confirms_delivery(sources: frozenset[str]):
    """Rows with proof that the transport carried the message body under a direct-delivery spec."""
    return and_(_ROW.message_source.in_(sorted(sources)), _ROW.body_sent.is_(True))


def _channel_acknowledged():
    """Whether a name addressed by this submission has a cursor covering this message."""
    alias = aliased(_ROW)
    message = ChannelMessageModel
    covered = select(1).select_from(alias).join(
        message, message.id == alias.message_id,
    ).where(
        alias.codex_wake_id == _ROW.codex_wake_id,
        alias.target_session_id == _ROW.target_session_id,
        alias.message_source == _ROW.message_source,
        alias.message_id == _ROW.message_id,
        alias.project_id == _ROW.project_id,
        alias.channel == _ROW.channel,
        message.project_id == _ROW.project_id,
        message.channel == _ROW.channel,
        channel_cursor_covers_mention(message.project_id, message.channel, alias.mention, message.created_at),
    ).correlate(_ROW).exists()
    return and_(_CODEX, _ROW.message_source == WAKE_MESSAGE_TABLE[WakeSource.CHANNEL],
                _ROW.codex_wake_id.is_not(None), covered)


def _delivery_view(row: ChannelWakeDeliveryModel, channel_acknowledged: bool) -> WakeDelivery:
    return row.to_pydantic().model_copy(update={"channel_acknowledged": channel_acknowledged})


class WakePushStore:
    """Rows of the two wake push tables in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    # ------------------------------------------------------------ bindings

    async def record_sent(self, project_id: str, channel: str, session_id: str, harness: HarnessId,
                          sent_at: datetime, *, now: datetime) -> None:
        """The session sent ``sent_at`` on the channel; an older send never replaces a newer one."""
        await self._upsert(project_id, channel, session_id, harness, now, sent_at=sent_at)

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
                await self._upsert_in(session, project, channel, session_id, harness, now, read_at=at)
            keep_stage = or_(_confirms_delivery(delivery_sources), _ROW.stage == WakeStage.DELIVERED.value)
            await session.execute(update(_ROW).where(
                rows, _ROW.stage.in_(_WRITTEN), _ROW.read_at.is_(None), _ROW.transport_at <= at,
            ).values(read_at=at, stage=case((keep_stage, _ROW.stage), else_=WakeStage.READ_CONFIRMED.value)))

    async def binding(self, project_id: str, channel: str, session_id: str) -> WakeBinding | None:
        query = select(_BIND).where(_BIND.project_id == project_id, _BIND.channel == channel,
                                    _BIND.session_id == session_id)
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).scalars().first()
            return row.to_pydantic() if row is not None else None

    async def latest_sender(self, project_id: str, channel: str, harnesses: Iterable[HarnessId],
                            since: datetime) -> str | None:
        """The session of these hosts that sent last on the channel, since a time."""
        query = select(_BIND.session_id).where(
            _BIND.project_id == project_id, _BIND.channel == channel, _BIND.sent_at >= since,
            _BIND.harness.in_([harness.value for harness in harnesses]),
        ).order_by(_BIND.sent_at.desc(), _BIND.session_id).limit(1)
        async with get_session(self._db_url) as session:
            return (await session.execute(query)).scalars().first()

    async def recent_senders(self, project_id: str, session_ids: Iterable[str], since: datetime) -> set[str]:
        """Those of these sessions that sent on any channel of the project since a time."""
        query = select(_BIND.session_id).where(
            _BIND.project_id == project_id, _BIND.session_id.in_(sorted(set(session_ids))), _BIND.sent_at >= since,
        ).distinct()
        async with get_session(self._db_url) as session:
            return set((await session.execute(query)).scalars())

    async def stored_message(self, message_id: str) -> tuple[str, str, datetime] | None:
        """(project id, channel, created_at) of a stored channel message, or None."""
        query = select(ChannelMessageModel.project_id, ChannelMessageModel.channel,
                       ChannelMessageModel.created_at).where(ChannelMessageModel.id == message_id)
        async with get_session(self._db_url) as session:
            row = (await session.execute(query)).first()
        return (row[0] or "", row[1], row[2]) if row is not None else None

    async def _upsert(self, project_id: str, channel: str, session_id: str, harness: HarnessId,
                      now: datetime, **values) -> None:
        async with get_session(self._db_url) as session:
            await self._upsert_in(session, project_id, channel, session_id, harness, now, **values)

    @staticmethod
    async def _upsert_in(session, project_id: str, channel: str, session_id: str, harness: HarnessId,
                         now: datetime, **values) -> None:
        """Insert the binding, or move the given fields; a time field only moves forward."""
        insert = sqlite_insert(_BIND).values(project_id=project_id, channel=channel, session_id=session_id,
                                             harness=harness.value, updated_at=now, **values)
        moved = {"updated_at": now}
        for key in values:
            column = getattr(_BIND, key)
            moved[key] = func.max(func.coalesce(column, insert.excluded[key]), insert.excluded[key])
        await session.execute(insert.on_conflict_do_update(
            index_elements=["project_id", "channel", "session_id"], set_=moved,
        ))

    # ------------------------------------------------------------ ledger

    async def record(self, row: WakeDelivery) -> bool:
        """Write a decided row; False when the message's mention has one already."""
        async with get_session(self._db_url) as session:
            written = await session.execute(sqlite_insert(_ROW).values(**_values(row)).on_conflict_do_nothing(
                index_elements=["message_source", "message_id", "mention"],
            ))
        return bool(written.rowcount)

    async def finish_many(self, row_ids: list[str], stage: WakeStage, *, reason: str = "", detail: str = "",
                          at: datetime, target_idle: bool | None = None, body_sent: bool | None = None,
                          queue_item_id: str | None = None) -> None:
        """Store one transport's outcome for all the mentions it carried in one write."""
        async with get_session(self._db_url) as session:
            await session.execute(update(_ROW).where(_ROW.id.in_(row_ids), _ROW.stage != WakeStage.DELIVERED).values(
                stage=stage.value, reason=reason, detail=detail[:DETAIL_MAX_CHARS],
                transport_at=at if stage != WakeStage.SKIPPED else None,
                target_idle=target_idle, body_sent=body_sent if stage == WakeStage.WRITTEN else None,
                queue_item_id=queue_item_id,
            ))
            # A fast target can report its prompt before the CLI returns.
            if queue_item_id:
                await session.execute(update(_ROW).where(
                    _ROW.id.in_(row_ids), _ROW.stage == WakeStage.DELIVERED, _CODEX,
                ).values(queue_item_id=queue_item_id))

    @staticmethod
    async def confirm_codex_input(session: AsyncSession, session_id: str, wake_id: str, at: datetime,
                                  delivery_sources: frozenset[str]) -> set[tuple[str, str, str]]:
        """Confirm one direct input, including all aliases carried by its submission."""
        confirmed = await session.execute(update(_ROW).where(
            _CODEX, _ROW.target_session_id == session_id, _ROW.codex_wake_id == wake_id,
            _ROW.message_source.in_(sorted(delivery_sources)), _ROW.reserved_at <= at,
            _ROW.stage.in_((WakeStage.ATTEMPTED, WakeStage.WRITTEN, WakeStage.FAILED)),
        ).values(stage=WakeStage.DELIVERED, turn_at=at, body_sent=True, reason="",
                 transport_at=func.coalesce(_ROW.transport_at, at)).returning(
                     _ROW.project_id, _ROW.channel, _ROW.mention))
        return {(project, channel, mention) for project, channel, mention in confirmed if project}

    async def last_attempt(self, session_id: str, project_id: str, channel: str) -> datetime | None:
        """When the session was last attempted on the channel."""
        query = select(func.max(_ROW.reserved_at)).where(
            _ROW.target_session_id == session_id, _ROW.project_id == project_id, _ROW.channel == channel, _COUNTED,
        )
        async with get_session(self._db_url) as session:
            return (await session.execute(query)).scalar_one()

    async def unturned_write(self, session_id: str) -> bool:
        """Whether a push written to the session has seen no turn of it since."""
        query = select(_ROW.id).where(_ROW.target_session_id == session_id, _ROW.stage.in_(_WRITTEN),
                                      _ROW.turn_at.is_(None)).limit(1)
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
                       _ROW.transport_at <= at, ~and_(_CODEX, direct))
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
        filters = [_CODEX, _ROW.project_id == project_id, _ROW.message_source.in_(sorted(sources))]
        acknowledged = _channel_acknowledged()
        if sender_session_id:
            filters.append(_ROW.sender_session_id == sender_session_id)
        if session_id:
            filters.append(_ROW.target_session_id == session_id)
        if message_id:
            filters.append(_ROW.message_id == message_id)
        else:
            filters.extend((
                _ROW.stage.in_((WakeStage.WRITTEN, WakeStage.ATTEMPTED)),
                _ROW.codex_wake_id.is_not(None),
                ~acknowledged,
            ))
            if overdue_at is not None and live_threads is not None:
                filters.append(or_(
                    _ROW.stage != WakeStage.WRITTEN, _ROW.transport_at.is_(None), _ROW.transport_at > overdue_at,
                    _ROW.target_session_id.in_(live_threads), _ROW.target_window_id.in_(open_windows),
                ))
        # Refusals have no physical submission. Keep their separate reasons on lookup.
        group = case((_ROW.stage == WakeStage.SKIPPED, _ROW.id),
                     else_=func.coalesce(_ROW.codex_wake_id, _ROW.message_id))
        ids = select(func.min(_ROW.id).label("id")).where(*filters).group_by(
            _ROW.target_session_id, _ROW.message_id, group,
        ).cte("submission_ids")
        total = select(func.count().label("total")).select_from(ids).subquery()
        oldest = func.coalesce(_ROW.transport_at, _ROW.reserved_at, _ROW.decided_at)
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
                          _ROW.turn_at.is_(None), _ROW.transport_at <= codex_before)
        missed = or_(and_(direct, or_(cc_miss, and_(codex_miss, _ROW.target_idle.is_(True)))),
                     and_(~direct, _written_without_news(legacy_before)))
        uncertain = and_(direct, codex_miss, _ROW.target_idle.is_(None))
        effect_time = case((_ROW.stage == WakeStage.DELIVERED.value, _ROW.turn_at),
                           else_=func.coalesce(_ROW.read_at, _ROW.turn_at))
        async with get_session(self._db_url) as session:
            effect_at = (await session.execute(select(func.max(effect_time)).where(
                host, _ROW.stage.in_(_EFFECT)))).scalar_one()
            since = and_(host, _ROW.stage.in_(_WRITTEN))
            if effect_at is not None:
                since = and_(since, _ROW.transport_at > effect_at)
            async def streak(condition):
                # One physical write may address several aliases of a session.
                attempts = select(_ROW.message_source, _ROW.message_id, _ROW.target_session_id).where(
                    since, condition,
                ).distinct().subquery()
                count = await session.scalar(select(func.count()).select_from(attempts))
                if count < threshold:
                    return count, None
                # Retain the Claude Code notice key even if an earlier write was busy.
                anchor = since if harness == HarnessId.CLAUDE_CODE else and_(since, condition)
                oldest = await session.scalar(select(_ROW).where(anchor).order_by(
                    _ROW.transport_at, _ROW.id).limit(1))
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


def _values(row: WakeDelivery) -> dict:
    return {
        "id": row.id, "message_id": row.message_id, "message_source": row.message_source,
        "project_id": row.project_id, "channel": row.channel, "mention": row.mention, "kind": row.kind,
        "sender": row.sender, "target_harness": row.target_harness, "target_session_id": row.target_session_id,
        "level": row.level, "stage": row.stage, "reason": row.reason, "decided_at": row.decided_at,
        "reserved_at": row.reserved_at, "transport_at": row.transport_at, "target_idle": row.target_idle,
        "body_sent": row.body_sent,
        "sender_session_id": row.sender_session_id, "target_window_id": row.target_window_id,
        "codex_wake_id": row.codex_wake_id, "queue_item_id": row.queue_item_id,
        "turn_at": row.turn_at, "read_at": row.read_at, "detail": row.detail[:DETAIL_MAX_CHARS],
    }

