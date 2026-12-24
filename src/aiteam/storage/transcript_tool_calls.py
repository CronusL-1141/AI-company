"""Writes the tool calls read from the hosts' transcripts into the activity table.

What a read found (aiteam.transcript_calls) and the position it reached are
one transaction: a process killed at any point leaves both or neither, and the next read
goes on from there.

The rows are the live ones: same primary key (aiteam.ids), so a call recorded by its hook
events is found, not added again, and an event that comes late finds the row of the
transcript (StorageRepository.record_cc_tool_activity, record_codex_tool_activity). Only gaps
are filled: a call without a row gets one, a row still running whose call has ended is closed
with what it does not say yet, a finished row is left as it is. A call read before it ended
is a running row, as it is live; the read that finds its result closes it.

What was written from a transcript says so, by phase, in the row's ``tool_events``
(``FROM_TRANSCRIPT``), which is also what lists the call among the events.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, bindparam, delete, func, literal_column, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from aiteam.clock import parse_utc
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import AgentActivityModel, CcTranscriptCutoffModel, CcTranscriptPositionModel
from aiteam.types import TranscriptCallEnd, TranscriptCallStart, TranscriptPosition

# On an event whose phase was read from the transcript, not reported by a hook.
FROM_TRANSCRIPT = {"recorded_from": "transcript"}

_CALL = AgentActivityModel
_POSITION = CcTranscriptPositionModel
_CUTOFF = CcTranscriptCutoffModel


@dataclass(frozen=True)
class CallRows:
    """Which activity rows a transcript's calls are: of this session, each under the id its host's
    call id gives (aiteam.ids)."""

    session_id: str
    row_id: Callable[[str], str]
    # A Codex row says when its call ended, a Claude Code one how long it took.
    end_is_dated: bool = False


class TranscriptToolCallStore:
    """Transcript positions and the activity rows filled in from transcripts, in one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def cutoff(self, host: int, now: datetime) -> datetime:
        """When this database started to take calls from a host's transcripts: ``now`` the first time it is asked."""
        asked = select(_CUTOFF.since).where(_CUTOFF.id == host)
        async with get_session(self._db_url) as session:
            if (since := await session.scalar(asked)) is None:
                await session.execute(sqlite_insert(_CUTOFF).values(id=host, since=now).on_conflict_do_nothing())
                since = await session.scalar(asked)
            return since

    async def positions(self, paths: Collection[str] | None = None) -> dict[str, TranscriptPosition]:
        """How far these transcripts (every known one if None) were read, for those that were."""
        query = select(_POSITION.path, _POSITION.offset, _POSITION.anchor, _POSITION.open)
        if paths is not None:
            query = query.where(_POSITION.path.in_(paths))
        async with get_session(self._db_url) as session:
            return {path: TranscriptPosition(*position) for path, *position in await session.execute(query)}

    async def forget(self, paths: Iterable[str]) -> None:
        """Drop the positions of transcripts that are gone."""
        if gone := [{"gone": path} for path in paths]:
            async with get_session(self._db_url) as session:
                await (await session.connection()).execute(
                    delete(_POSITION.__table__).where(_POSITION.path == bindparam("gone")), gone)

    async def recorded(self, rows: CallRows, tool_use_ids: Iterable[str]) -> dict[str, Collection[str]]:
        """Those of the calls that have an activity row, with the phases ("start", "end") that came of each."""
        ids = {rows.row_id(call_id): call_id for call_id in tool_use_ids}
        async with get_session(self._db_url) as session:
            found = await session.execute(select(_CALL.id, _CALL.status, _CALL.tool_events).where(_CALL.id.in_(ids)))
            return {ids[row_id]: _came(status, marks) for row_id, status, marks in found}

    async def pass_over(self, path: str, position: TranscriptPosition) -> None:
        """Store the position a transcript was read up to, and nothing of what is in it."""
        async with get_session(self._db_url) as session:
            await _move_to(session, path, position)

    async def record(
        self, path: str, position: TranscriptPosition, rows: CallRows, *, agent_id: str, agent_name: str,
        starts: Sequence[TranscriptCallStart], ends: Sequence[TranscriptCallEnd],
    ) -> None:
        """Add ``starts`` as calls of ``agent_id``, close the running calls among ``ends``, and
        store the position they were read up to."""
        said = {**({"agent_name": agent_name} if agent_name else {}), **FROM_TRANSCRIPT}
        async with get_session(self._db_url) as session:
            await begin_write(session)
            if starts:
                await session.execute(sqlite_insert(_CALL).on_conflict_do_nothing(index_elements=[_CALL.id]), [{
                    "id": rows.row_id(call.tool_use_id), "agent_id": agent_id,
                    "session_id": rows.session_id, "tool_name": call.tool_name, "input_summary": call.input_summary,
                    "timestamp": parse_utc(call.at), "status": "running", "turn_id": call.turn_id,
                    "tool_events": {"start": said},
                } for call in starts])
            await _close(session, {rows.row_id(call.tool_use_id): call for call in ends}, said, rows.end_is_dated)
            await _move_to(session, path, position)


def _came(status: str, marks: dict | None) -> list[str]:
    """The phases of a call that were handled as they came, or made up for: what they leave beside
    the row is there.

    The row itself tells, whichever version wrote it. An end closes it, after what the end
    leaves; and only a start leaves it running. What a closed row does not tell is whether
    its start came before: ``marks`` says so, and a row without any is of v1.19.0, which marked
    nothing and handled both.
    """
    if status == "running":
        return ["start"]
    return ["start", "end"] if marks is None or "start" in marks else ["end"]


async def _move_to(session: AsyncSession, path: str, position: TranscriptPosition) -> None:
    await session.execute(sqlite_insert(_POSITION).values(path=path, **asdict(position)).on_conflict_do_update(
        index_elements=[_POSITION.path], set_=asdict(position)))


async def _close(
    session: AsyncSession, ends: dict[str, TranscriptCallEnd], said: dict[str, str], dated: bool,
) -> None:
    """End the running rows among ``ends``; each spans its own start to the result. What a row says
    already is kept."""
    running = (await session.execute(
        select(_CALL.id, _CALL.timestamp).where(_CALL.id.in_(ends), _CALL.status == "running"))).all()
    if not running:
        return
    events = func.json_insert(func.coalesce(_CALL.tool_events, func.json("{}")), "$.end", func.json(json.dumps(said)))
    statement = update(_CALL.__table__).where(_CALL.id == bindparam("call")).values(
        status=bindparam("ended"), tool_events=events, output_summary=_kept(_CALL.output_summary, "output"),
        error=_kept(_CALL.error, "why"), duration_ms=_kept(_CALL.duration_ms, "took"),
        ended_at=_kept(_CALL.ended_at, "at"))
    await (await session.connection()).execute(statement, [{
        "call": row_id, "ended": "completed" if (end := ends[row_id]).error is None else "error",
        "output": end.output_summary, "why": end.error,
        "took": None if dated else max(0, int((parse_utc(end.at) - started).total_seconds() * 1000)),
        "at": parse_utc(end.at) if dated else None,
    } for row_id, started in running])


def _kept(column: InstrumentedAttribute, otherwise: str) -> ColumnElement:
    """The value a row has, or the parameter ``otherwise`` for one that has none."""
    return func.coalesce(func.nullif(column, literal_column("''")), bindparam(otherwise, type_=column.type))
