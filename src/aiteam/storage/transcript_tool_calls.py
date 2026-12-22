"""Writes the tool calls read from Claude Code transcripts into the activity table.

What a read found (aiteam.services.transcript_tool_calls) and the position it reached are
one transaction: a process killed at any point leaves both or neither, and the next read
goes on from there.

The rows are the live ones: same primary key (session id and the host's call id), so a call
recorded by its hook events is found, not added again, and an event that comes late finds
the row of the transcript (StorageRepository.record_cc_tool_activity). Only gaps are filled:
a call without a row gets one, a row still running whose call has ended is closed, a
finished row is left as it is. A call read before it ended is a running row, as it is live;
the read that finds its result closes it.

What was written from a transcript says so, by phase, in the row's ``tool_events``
(``FROM_TRANSCRIPT``), which is also what lists the call among the events.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime

from sqlalchemy import bindparam, delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import parse_utc
from aiteam.ids import cc_tool_activity_id
from aiteam.services.transcript_tool_calls import CallEnd, CallStart, Position
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import AgentActivityModel, CcTranscriptCutoffModel, CcTranscriptPositionModel

# On an event whose phase was read from the transcript, not reported by a hook.
FROM_TRANSCRIPT = {"recorded_from": "transcript"}

_CALL = AgentActivityModel
_POSITION = CcTranscriptPositionModel
_CUTOFF = CcTranscriptCutoffModel


class TranscriptToolCallStore:
    """Transcript positions and the activity rows filled in from transcripts, in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def cutoff(self, now: datetime) -> datetime:
        """When this database started to take calls from transcripts: ``now`` the first time it is asked."""
        async with get_session(self._db_url) as session:
            if (since := await session.scalar(select(_CUTOFF.since))) is None:
                await session.execute(sqlite_insert(_CUTOFF).values(id=1, since=now).on_conflict_do_nothing())
                since = await session.scalar(select(_CUTOFF.since))
            return since

    async def positions(self, paths: Collection[str] | None = None) -> dict[str, Position]:
        """How far these transcripts (every known one if None) were read, for those that were."""
        query = select(_POSITION.path, _POSITION.offset, _POSITION.anchor)
        if paths is not None:
            query = query.where(_POSITION.path.in_(paths))
        async with get_session(self._db_url) as session:
            return {path: Position(offset, anchor) for path, offset, anchor in await session.execute(query)}

    async def forget(self, paths: Iterable[str]) -> None:
        """Drop the positions of transcripts that are gone."""
        if gone := [{"gone": path} for path in paths]:
            async with get_session(self._db_url) as session:
                await (await session.connection()).execute(
                    delete(_POSITION.__table__).where(_POSITION.path == bindparam("gone")), gone)

    async def unrecorded(self, session_id: str, calls: Sequence[CallStart]) -> list[CallStart]:
        """The calls that have no activity row yet."""
        ids = {cc_tool_activity_id(session_id, call.tool_use_id): call for call in calls}
        async with get_session(self._db_url) as session:
            known = set(await session.scalars(select(_CALL.id).where(_CALL.id.in_(ids))))
        return [call for row_id, call in ids.items() if row_id not in known]

    async def record(
        self, path: str, position: Position, *, session_id: str, agent_id: str, agent_name: str,
        starts: Sequence[CallStart], ends: Sequence[CallEnd],
    ) -> None:
        """Add ``starts`` as calls of ``agent_id``, close the running calls among ``ends``, and
        store the position they were read up to."""
        said = {**({"agent_name": agent_name} if agent_name else {}), **FROM_TRANSCRIPT}
        async with get_session(self._db_url) as session:
            await begin_write(session)
            if starts:
                await session.execute(sqlite_insert(_CALL).on_conflict_do_nothing(index_elements=[_CALL.id]), [{
                    "id": cc_tool_activity_id(session_id, call.tool_use_id), "agent_id": agent_id,
                    "session_id": session_id, "tool_name": call.tool_name, "input_summary": call.input_summary,
                    "timestamp": parse_utc(call.at), "status": "running", "tool_events": {"start": said},
                } for call in starts])
            await _close(session, {cc_tool_activity_id(session_id, call.tool_use_id): call for call in ends}, said)
            await session.execute(
                sqlite_insert(_POSITION).values(path=path, offset=position.offset, anchor=position.anchor)
                .on_conflict_do_update(index_elements=[_POSITION.path],
                                       set_={"offset": position.offset, "anchor": position.anchor}))


async def _close(session: AsyncSession, ends: dict[str, CallEnd], said: dict[str, str]) -> None:
    """End the running rows among ``ends``; each spans its own start to the result."""
    running = (await session.execute(
        select(_CALL.id, _CALL.timestamp).where(_CALL.id.in_(ends), _CALL.status == "running"))).all()
    if not running:
        return
    events = func.json_insert(func.coalesce(_CALL.tool_events, func.json("{}")), "$.end", func.json(json.dumps(said)))
    statement = update(_CALL.__table__).where(_CALL.id == bindparam("call")).values(
        status=bindparam("ended"), output_summary=bindparam("output"), error=bindparam("why"),
        duration_ms=bindparam("took"), tool_events=events)
    await (await session.connection()).execute(statement, [{
        "call": row_id, "ended": "completed" if (end := ends[row_id]).error is None else "error",
        "output": end.output_summary, "why": end.error,
        "took": max(0, int((parse_utc(end.at) - started).total_seconds() * 1000)),
    } for row_id, started in running])
