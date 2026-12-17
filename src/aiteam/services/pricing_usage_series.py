"""What usage over time costs: the settled amounts by local day or hour (docs/usage-overview-design.md section 5).

Read settled amounts from the ledger. Codex prices at recording time and Claude
prices while measuring its transcript. They add up by the moment of the
request, so the reset of a plan limit changes nothing here. What has no amount is
counted by model and never shown as 0.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import parse_utc
from aiteam.services import claude_tariff
from aiteam.services.series_frame import Palette, SeriesFrame, model_key, read_frame
from aiteam.storage import pricing_usage_series as store
from aiteam.storage.codex_usage_charges import pending_count
from aiteam.storage.connection import get_session
from aiteam.storage.partition import measured_origins
from aiteam.storage.pricing_usage_series import StepAmount
from aiteam.storage.usage_imports import first_catalogs as imported_first_catalogs
from aiteam.sync import context as sync_context
from aiteam.types import (
    HarnessId,
    PricingCatalogVersion,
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
    # Only local Codex work is waiting for this machine's pricer.
    origin, harness = query.scope.origin, query.scope.harness
    waits = (origin is None or origin in measured_origins()) and harness in (None, HarnessId.CODEX)
    async with get_session(db_url) as session:
        frame = await read_frame(session, query, now=now)
        axis = frame.axis
        amounts = await store.step_amounts(session, axis, query.group_by, query.scope)
        priced_hosts = await store.hosts_with_amounts(session)
        pending = await pending_count(session) if waits else 0
        versions, first_catalogs = await _catalogs(session, frame, query)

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
        catalog_version=versions.get(HarnessId.CODEX.value),
        catalog_versions=[PricingCatalogVersion(harness=key, version=value) for key, value in versions.items()],
        first_catalogs=first_catalogs,
    )


async def _catalogs(
    session: AsyncSession, frame: SeriesFrame, query: SeriesQuery,
) -> tuple[dict[str, str], list[PricingFirstCatalog]]:
    """Each host has its own price history. Only a local amount can name a current version."""
    settled = await store.first_settled(session, frame.axis, query.scope)
    local = measured_origins()
    starts: dict[str, int] = {}
    for (origin, host), epoch in settled.items():
        if origin in local:
            starts[host] = min(epoch, starts.get(host, epoch))
    versions: dict[str, str] = {}
    notices: list[PricingFirstCatalog] = []
    own = sync_context.node_id()
    codex, claude = HarnessId.CODEX.value, HarnessId.CLAUDE_CODE.value
    if codex in starts and (catalogs := await store.catalogs_in_use(session)):
        first, latest = catalogs
        versions[codex] = latest.version
        _note(notices, frame, own, codex, starts[codex], first)
    if claude in starts:
        prices = await asyncio.to_thread(claude_tariff.history)
        versions[claude] = prices.latest["version"]
        _note(notices, frame, own, claude, starts[claude], _period(claude_tariff.first_catalog()))
    for origin, computer in frame.computers.items():
        for host, period in imported_first_catalogs(computer).items():
            epoch = settled.get((origin, host))
            if epoch is not None:
                _note(notices, frame, origin, host, epoch, _period(period))
    return versions, notices


def _period(period: dict[str, str]) -> store.CatalogInUse:
    # The import reader and the bundled catalog validate the timestamp before it is stored.
    since = parse_utc(period["in_use_from"])
    if since is None:
        raise ValueError("invalid first catalog timestamp")
    return store.CatalogInUse(period["version"], since)


def _note(
    notices: list[PricingFirstCatalog], frame: SeriesFrame, origin: str, harness: str,
    earliest: int, first: store.CatalogInUse,
) -> None:
    since = int(first.since.timestamp())
    if frame.clock.day(earliest) < frame.clock.day(since):
        notices.append(PricingFirstCatalog(
            origin=origin, harness=harness, version=first.version, in_use_from=frame.clock.moment(since)))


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
