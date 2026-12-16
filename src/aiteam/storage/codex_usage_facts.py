"""Reading this node's response records back from the usage journal, for what is derived from them."""

from __future__ import annotations

import asyncio

from pydantic import ValidationError
from sqlalchemy import ColumnElement, Select, Text, select, true, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.storage.models import CodexUsageObservationModel
from aiteam.storage.partition import own
from aiteam.sync import context as sync_context
from aiteam.types import CodexUsageObservation

_Obs = CodexUsageObservationModel


def ledger_rows(*conditions) -> Select:
    """This node's response records meeting ``conditions``, as ``(seq, payload text)``."""
    return select(_Obs.seq, type_coerce(_Obs.payload, Text)).where(
        own(_Obs.origin_node), _Obs.kind == "ledger", *conditions,
    )


def recorded_here(response_id: ColumnElement[str]) -> ColumnElement[bool]:
    """Whether a response is this node's. Only a database with other nodes' facts in it has to look it up."""
    if sync_context.own_origins() is None:
        return true()
    return select(_Obs.observation_id).where(
        _Obs.response_id == response_id, own(_Obs.origin_node)).correlate_except(_Obs).exists()


async def decoded(session: AsyncSession, query: Select) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    """``(seq, payload text)`` rows decoded off the event loop; returns the facts and the unreadable count."""
    rows = (await session.execute(query)).all()
    return await asyncio.to_thread(_decode, rows)


def _decode(rows: list) -> tuple[list[tuple[int, CodexUsageObservation]], int]:
    facts, unreadable = [], 0
    for seq, payload in rows:
        try:
            facts.append((int(seq), CodexUsageObservation.model_validate_json(payload)))
        except ValidationError:
            unreadable += 1
    return facts, unreadable
