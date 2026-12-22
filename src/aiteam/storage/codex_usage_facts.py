"""Reading this node's response records back from the usage journal, for what is derived from them."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator

from pydantic import ValidationError
from sqlalchemy import ColumnElement, Select, Text, select, true, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.services.codex_usage_rules import counted_records
from aiteam.storage.compressed_columns import CompressedJSON
from aiteam.storage.models import CodexUsageObservationModel
from aiteam.storage.partition import own
from aiteam.sync import context as sync_context
from aiteam.types import CodexUsageObservation

_Obs = CodexUsageObservationModel
# Ids per IN (...) list.
_CHUNK = 400


def id_chunks(ids: Iterable[str]) -> Iterator[list[str]]:
    """``ids`` sorted and deduplicated, in slices short enough for one ``IN (...)`` list."""
    ordered = sorted(set(ids))
    for offset in range(0, len(ordered), _CHUNK):
        yield ordered[offset:offset + _CHUNK]


def ledger_rows(*conditions) -> Select:
    """This node's response records meeting ``conditions``, as ``(seq, payload as stored)``."""
    return select(_Obs.seq, type_coerce(_Obs.payload, Text)).where(
        own(_Obs.origin_node), _Obs.kind == "ledger", *conditions,
    )


def recorded_here(response_id: ColumnElement[str]) -> ColumnElement[bool]:
    """Whether a response is this node's. Only a database with other nodes' facts in it has to look it up."""
    if sync_context.own_origins() is None:
        return true()
    return select(_Obs.observation_id).where(
        _Obs.response_id == response_id, own(_Obs.origin_node)).correlate_except(_Obs).exists()


async def counted_here(
    session: AsyncSession, records: list[tuple[int, CodexUsageObservation]],
) -> dict[str, tuple[int, CodexUsageObservation]]:
    """The record each response counts by (codex_usage_rules.counted_records), given every record of it."""
    # Asked only where a record does not name its thread, which tells by itself whose it is.
    parents = {value.parent_thread_id for _, value in records if value.thread_id is None and value.parent_thread_id}
    with_responses: set[str] = set()
    for chunk in id_chunks(parents):
        with_responses.update(await session.scalars(select(_Obs.session_id).distinct().where(
            own(_Obs.origin_node), _Obs.kind == "ledger", _Obs.session_id.in_(chunk))))
    return counted_records(records, with_responses)


async def decoded(session: AsyncSession, query: Select) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    """``ledger_rows`` rows decoded off the event loop; returns the facts and the unreadable count."""
    rows = (await session.execute(query)).all()
    return await asyncio.to_thread(_decode, rows)


def _decode(rows: list) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    facts, unreadable = [], 0
    for seq, payload in rows:
        try:
            facts.append((int(seq), CodexUsageObservation.model_validate_json(CompressedJSON.plain(payload))))
        except ValidationError:
            unreadable += 1
    return facts, unreadable
