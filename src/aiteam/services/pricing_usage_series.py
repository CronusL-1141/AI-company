"""What usage over time costs: the settled amounts by local day or hour (docs/usage-overview-design.md section 5).

Amounts are read, never computed: each request got its price once, when it was recorded
(aiteam.services.codex_usage_charges), and stays at it. They add up by the moment of the
request, so the reset of a plan limit changes nothing here. What has no amount is
counted by model and never shown as 0.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.services.series_frame import Palette, SeriesFrame, model_key, read_frame
from aiteam.storage import pricing_usage_series as store
from aiteam.storage.codex_usage_charges import pending_count
from aiteam.storage.connection import get_session
from aiteam.storage.partition import is_imported, is_own
from aiteam.storage.pricing_usage_series import StepAmount
from aiteam.sync import context as sync_context
from aiteam.types import (
    HarnessId,
    PricingFirstCatalog,
    PricingUnpricedUsage,
    PricingUsageSeries,
    PricingUsageSeriesBucket,
    PricingUsageSeriesValue,
    SeriesQuery,
)

_PICO_DIGITS = 12  # amounts are stored in 10^-12 dollars


async def pricing_usage_series(db_url: str, query: SeriesQuery, *, now: datetime) -> PricingUsageSeries:
    """The last ``span`` local days or hours of usage in scope at API prices, split by ``group_by``."""
    # Only local work is waiting for this machine's pricer.
    origin = query.scope.origin
    here = origin is None or (not is_imported(origin) and is_own(origin))
    async with get_session(db_url) as session:
        frame = await read_frame(session, query, now=now)
        axis = frame.axis
        amounts = await store.step_amounts(session, axis, query.group_by, query.scope)
        priced_hosts = await store.hosts_with_amounts(session)
        pending = await pending_count(session) if here else 0
        catalog_version, first_catalogs = await _catalogs(session, frame, query)

    steps: dict[int, list[StepAmount]] = defaultdict(list)
    for row in amounts:
        steps[row.step].append(row)
    return PricingUsageSeries(
        buckets=[_bucket(step.label, steps.get(step.key, []), frame.palette) for step in axis.steps],
        unpriced=[PricingUnpricedUsage(key=model_key(*who), harness=who[0], model=who[1] or None, requests=count)
                  for who, count in _left_out(amounts).most_common()],
        # Codex has prices even where nothing of it is priced yet.
        unpriced_hosts=sorted({row.harness for row in amounts} - priced_hosts - {HarnessId.CODEX.value}),
        pending_requests=pending,
        catalog_version=catalog_version,
        first_catalogs=first_catalogs,
    )


async def _catalogs(
    session: AsyncSession, frame: SeriesFrame, query: SeriesQuery,
) -> tuple[str | None, list[PricingFirstCatalog]]:
    """Report the current local version and each computer's own historical price notice."""
    settled = await store.first_settled_by_origin(session, frame.axis, query.scope)
    local = min((at for key, at in settled.items() if not is_imported(key) and is_own(key)), default=None)
    catalogs = None if local is None else await store.catalogs_in_use(session)
    notices: list[PricingFirstCatalog] = []

    def note(origin: str, earliest: int, version: str, start: datetime) -> None:
        since = int(start.timestamp())
        if frame.clock.day(earliest) < frame.clock.day(since):
            notices.append(PricingFirstCatalog(
                origin=origin, version=version, in_use_from=frame.clock.moment(since)))

    if catalogs and local is not None:
        first, _ = catalogs
        note(sync_context.node_id(), local, first.version, first.since)
    for origin, computer in frame.computers.items():
        if origin in settled and (period := computer.first_catalog):
            note(origin, settled[origin], period["version"], datetime.fromisoformat(period["in_use_from"]))
    return catalogs[1].version if catalogs else None, notices


def _bucket(start: str, rows: list[StepAmount], palette: Palette) -> PricingUsageSeriesBucket:
    groups: dict[str, list[StepAmount]] = defaultdict(list)
    for row in rows:
        groups[palette.key(row.harness, row.group)].append(row)
    return PricingUsageSeriesBucket(
        start=start, values={key: _value(members) for key, members in groups.items()},
        unpriced={model_key(*who): count for who, count in _left_out(rows).items()},
    )


def _value(rows: list[StepAmount]) -> PricingUsageSeriesValue:
    known = [row.amount_pico_usd for row in rows if row.amount_pico_usd is not None]
    return PricingUsageSeriesValue(
        # Added up in whole units; only the sum becomes a decimal.
        amount_usd=Decimal(sum(known)).scaleb(-_PICO_DIGITS) if known else None,
        priced_requests=sum(row.priced for row in rows), unpriced_requests=sum(row.unpriced for row in rows),
        assumed_tier_requests=sum(row.assumed_tier for row in rows),
    )


def _left_out(rows: Iterable[StepAmount]) -> Counter[tuple[str, str]]:
    """(host, model) -> its requests without an amount, for those that have any."""
    counts: Counter[tuple[str, str]] = Counter()
    for row in rows:
        if row.unpriced:
            counts[row.harness, row.model] += row.unpriced
    return counts
