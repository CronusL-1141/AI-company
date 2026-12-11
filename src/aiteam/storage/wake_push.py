"""Wake push rows: what sessions did on channels, and the ledger of pushes (two local tables).

* ``channel_wake_bindings``: per (project, channel, session) the latest checked send
  (taking the conversation over), the latest read and a channel_wait in flight;
* ``channel_wake_deliveries``: the ledger, one row per mention of a message.

The rules (who is addressed, what is merged, what the budget allows) live in
``aiteam.api.wake_push``; this module reads rows and runs the writes those rules
decide. A row counts as an attempt (merging and the budget) from its reservation
on, whatever the transport made of it, unless nothing was sent after all (stage
``skipped``: the switch went off before the transport, or the transport refused).

Nothing here touches read watermarks (machine check I26, item 7).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import ChannelMessageModel, ChannelWakeBindingModel, ChannelWakeDeliveryModel
from aiteam.types import HarnessId, WakeBinding, WakeDelivery, WakeStage

# A transport's failure detail as the ledger keeps it (aiteam.api.wake_push.transport says the same).
DETAIL_MAX_CHARS = 200
_BIND = ChannelWakeBindingModel
_ROW = ChannelWakeDeliveryModel
# Stages a written row moves through; a turn or a read after the write is recorded on them.
_WRITTEN = (WakeStage.WRITTEN.value, WakeStage.OBSERVED_TURN.value, WakeStage.READ_CONFIRMED.value)
# A push that showed an effect: a turn within a minute of its write, or a read of its channel after it.
_EFFECT = (WakeStage.OBSERVED_TURN.value, WakeStage.READ_CONFIRMED.value)
_COUNTED = and_(_ROW.reserved_at.is_not(None), _ROW.stage != WakeStage.SKIPPED.value)


def _written_without_news(before: datetime):
    """A write from before ``before`` with neither a turn nor a read recorded since (one that reads as unknown)."""
    return and_(_ROW.stage == WakeStage.WRITTEN.value, _ROW.transport_at < before,
                _ROW.turn_at.is_(None), _ROW.read_at.is_(None))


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
                          at: datetime, *, now: datetime) -> None:
        """The session read the channel at ``at``; its written pushes there are read since.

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
            await session.execute(update(_ROW).where(
                rows, _ROW.stage.in_(_WRITTEN), _ROW.read_at.is_(None), _ROW.transport_at <= at,
            ).values(read_at=at, stage=WakeStage.READ_CONFIRMED.value))

    async def start_wait(self, project_id: str, channel: str, session_id: str, harness: HarnessId,
                         call_id: str, until: datetime, *, now: datetime) -> None:
        """A channel_wait of the session on the channel is in flight until ``until``."""
        await self._upsert(project_id, channel, session_id, harness, now, wait_until=until, wait_call_id=call_id)

    async def end_waits(self, session_id: str, *, now: datetime) -> None:
        """Whatever channel_wait the session had in flight is over."""
        async with get_session(self._db_url) as session:
            await session.execute(update(_BIND).where(
                _BIND.session_id == session_id, _BIND.wait_until.is_not(None),
            ).values(wait_until=None, wait_call_id=None, updated_at=now))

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
            if key in ("sent_at", "read_at"):
                moved[key] = func.max(func.coalesce(column, insert.excluded[key]), insert.excluded[key])
            else:
                moved[key] = insert.excluded[key]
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

    async def finish(self, row_id: str, stage: WakeStage, *, reason: str = "", detail: str = "",
                     at: datetime) -> None:
        """What became of a reserved row: skipped after all, written or failed."""
        async with get_session(self._db_url) as session:
            await session.execute(update(_ROW).where(_ROW.id == row_id).values(
                stage=stage.value, reason=reason, detail=detail[:DETAIL_MAX_CHARS],
                transport_at=at if stage != WakeStage.SKIPPED else None,
            ))

    async def attempts_since(self, session_id: str, since: datetime) -> int:
        """Attempts at the session since a time (every channel)."""
        query = select(func.count()).select_from(_ROW).where(
            _ROW.target_session_id == session_id, _ROW.reserved_at >= since, _COUNTED,
        )
        async with get_session(self._db_url) as session:
            return int((await session.execute(query)).scalar_one())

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

    async def turn_pending(self, session_id: str) -> bool:
        """Whether a turn of the session would change anything: a wait in flight, or an unturned write."""
        waits = select(_BIND.session_id).where(_BIND.session_id == session_id,
                                               _BIND.wait_until.is_not(None)).limit(1)
        async with get_session(self._db_url) as session:
            if (await session.execute(waits)).first() is not None:
                return True
        return await self.unturned_write(session_id)

    async def record_turn(self, session_id: str, at: datetime, *, observed_within_s: float) -> None:
        """The session started a turn: its waits are over, its written pushes have their first turn.

        A push written at most ``observed_within_s`` before the turn becomes ``observed_turn``.
        """
        async with get_session(self._db_url) as session:
            await begin_write(session)
            await session.execute(update(_BIND).where(
                _BIND.session_id == session_id, _BIND.wait_until.is_not(None),
            ).values(wait_until=None, wait_call_id=None, updated_at=at))
            pending = and_(_ROW.target_session_id == session_id, _ROW.stage.in_(_WRITTEN), _ROW.turn_at.is_(None),
                           _ROW.transport_at <= at)
            await session.execute(update(_ROW).where(
                pending, _ROW.stage == WakeStage.WRITTEN.value,
                _ROW.transport_at >= at - timedelta(seconds=observed_within_s),
            ).values(turn_at=at, stage=WakeStage.OBSERVED_TURN.value))
            await session.execute(update(_ROW).where(pending).values(turn_at=at))

    async def rows(self, *, project_id: str = "", message_id: str = "", session_id: str = "",
                   since: datetime | None = None, limit: int) -> tuple[list[WakeDelivery], int]:
        """The newest rows (of a project, a message, a target session, since a time) and how many match."""
        where = _scope(project_id, since)
        if message_id:
            where.append(_ROW.message_id == message_id)
        if session_id:
            where.append(_ROW.target_session_id == session_id)
        async with get_session(self._db_url) as session:
            total = int((await session.execute(select(func.count()).select_from(_ROW).where(*where))).scalar_one())
            found = (await session.execute(select(_ROW).where(*where).order_by(
                _ROW.decided_at.desc(), _ROW.id).limit(limit))).scalars()
            return [row.to_pydantic() for row in found], total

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

    async def without_news(self, *, since: datetime, before: datetime) -> list[tuple[str, str, int]]:
        """(target host, stage, rows) of the rows since a time that read as unknown at ``before``:
        written with no turn or read since, or attempted, from before it."""
        stale = or_(_written_without_news(before),
                    and_(_ROW.stage == WakeStage.ATTEMPTED.value, _ROW.reserved_at < before))
        query = select(_ROW.target_harness, _ROW.stage, func.count()).where(
            _ROW.decided_at >= since, stale).group_by(_ROW.target_harness, _ROW.stage)
        async with get_session(self._db_url) as session:
            return [(h or "", stage, int(n)) for h, stage, n in await session.execute(query)]

    async def since_last_effect(self, harness: HarnessId, *, before: datetime,
                                ) -> tuple[bool, int, WakeDelivery | None]:
        """The host's pushes written since a push last showed an effect (the turn or read that
        showed it was seen): (whether one ever did, how many of those read as unknown at ``before``,
        the oldest of those)."""
        host = _ROW.target_harness == harness.value
        async with get_session(self._db_url) as session:
            effect_at = (await session.execute(select(func.max(func.coalesce(_ROW.read_at, _ROW.turn_at))).where(
                host, _ROW.stage.in_(_EFFECT)))).scalar_one()
            since = and_(host, _ROW.stage.in_(_WRITTEN))
            if effect_at is not None:
                since = and_(since, _ROW.transport_at > effect_at)
            unknown = int((await session.execute(select(func.count()).select_from(_ROW).where(
                since, _written_without_news(before)))).scalar_one())
            oldest = (await session.execute(select(_ROW).where(since).order_by(
                _ROW.transport_at, _ROW.id).limit(1))).scalars().first()
            return effect_at is not None, unknown, oldest.to_pydantic() if oldest is not None else None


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
        "reserved_at": row.reserved_at, "transport_at": row.transport_at, "turn_at": row.turn_at,
        "read_at": row.read_at, "detail": row.detail[:DETAIL_MAX_CHARS],
    }

