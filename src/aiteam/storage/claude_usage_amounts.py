"""Store Claude Code transcript amounts next to the measured usage they describe."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import NamedTuple

from sqlalchemy import Row, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.storage.models import PricingUsageBucketModel
from aiteam.storage.partition import imported, measured_origins
from aiteam.types import PricingClaudeBucket
from aiteam.usage_tally import BucketKey

_Price = PricingUsageBucketModel.__table__
_KEY = ("source_id", "bucket_epoch", "model", "service_tier")
_AMOUNTS = ("amount_pico_usd", "priced_requests", "assumed_tier_requests")


class ClaudeAmountCell(NamedTuple):
    key: BucketKey
    origin: str
    pricing: PricingClaudeBucket
    replace: bool = False  # A fresh realtime measurement changed the usage facts.


class ClaudeAmountWrite(NamedTuple):
    inserted: int = 0
    filled: int = 0
    newly_priced: int = 0


async def stored_claude_amounts(session: AsyncSession, source_id: str) -> dict[BucketKey, Row]:
    rows = await session.execute(select(_Price).where(
        _Price.c.source_id == source_id, ~imported(_Price.c.origin_node),
    ))
    return {(row.bucket_epoch, row.model, row.service_tier): row for row in rows}


async def write_claude_amounts(
    session: AsyncSession,
    source_id: str,
    cells: Collection[ClaudeAmountCell],
    stored: Mapping[BucketKey, Row],
    *,
    apply: bool,
) -> ClaudeAmountWrite:
    """Settle the selected cells inside the transaction that owns their usage facts."""
    rows = []
    local = measured_origins()
    inserted = filled = newly_priced = 0
    for cell in cells:
        old = stored.get(cell.key)
        quote = cell.pricing
        if old is None:
            inserted += 1
            newly_priced += quote.priced_requests
        # The usage may predate sync. Fill a local price under the same key
        # without rewriting its original node or touching a synced price.
        elif old.origin_node not in local:
            continue
        elif not cell.replace:
            if old.amount_pico_usd is not None or old.priced_requests or not quote.priced_requests:
                continue
            filled += 1
            newly_priced += quote.priced_requests
        rows.append(dict(zip(
            (*_KEY, *_AMOUNTS, "origin_node"),
            (source_id, *cell.key, quote.amount_pico_usd, quote.priced_requests, 0, cell.origin),
            strict=True,
        )))
    if rows and apply:
        statement = insert(_Price)
        await session.execute(statement.on_conflict_do_update(
            index_elements=_KEY,
            set_={name: statement.excluded[name] for name in _AMOUNTS},
        ), rows)
    return ClaudeAmountWrite(inserted, filled, newly_priced)
