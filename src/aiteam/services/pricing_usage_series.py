"""What usage over time costs: the settled amounts by local day or hour (docs/usage-overview-design.md section 5).

Read settled amounts from the ledger. Codex prices at recording time and Claude
prices while measuring its transcript. They add up by the moment of the
request, so the reset of a plan limit changes nothing here. What has no amount is
counted by model and never shown as 0.

One series (:func:`pricing_usage_series`) and all those of the overview page
(:func:`pricing_usage_overview`) are made alike: the rows of an axis, read in one snapshot
with everything else they need, and what applies to every series of an answer
(:class:`_Prices`).
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import cache
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import parse_utc
from aiteam.local_steps import LocalClock, StepAxis
from aiteam.services import claude_tariff
from aiteam.services.overview_frame import SPLITS, overview, overview_frame
from aiteam.services.series_frame import GroupedSteps, Ledger, model_key, read_ledger, recorded_from
from aiteam.storage import pricing_usage_series as store
from aiteam.storage.codex_usage_charges import pending_count
from aiteam.storage.partition import measured_origins
from aiteam.storage.pricing_usage_series import CatalogInUse, StepAmount
from aiteam.storage.usage_imports import first_catalogs as imported_first_catalogs
from aiteam.storage.usage_series import snapshot
from aiteam.sync import context as sync_context
from aiteam.types import (
    HarnessId,
    OverviewQuery,
    PricingCatalogVersion,
    PricingFirstCatalog,
    PricingUnpricedUsage,
    PricingUsageSeries,
    PricingUsageSeriesBucket,
    SeriesQuery,
    UsageOverview,
    UsageScope,
    UsageSeriesGrouping,
)

_PICO_DIGITS = 12  # amounts are stored in 10^-12 dollars


async def pricing_usage_series(db_url: str, query: SeriesQuery, *, now: datetime) -> PricingUsageSeries:
    """The usage in scope of each step asked for at API prices, split by ``group_by``."""
    async with snapshot(db_url) as session:
        ledger = await read_ledger(session, [query.group_by], now=now)
        axis = ledger.clock.axis(query.grain, query.span, ledger.now)
        rows = await store.step_amounts(session, axis, [query.group_by], query.scope)
        prices = await _read_prices(session, ledger, query.scope, rows)
    return _Reading(ledger, prices, axis, [query.group_by], rows).series(
        range(len(axis.steps)), query.group_by, fold=query.fold)


async def pricing_usage_overview(
    db_url: str, query: OverviewQuery, *, now: datetime,
) -> UsageOverview[PricingUsageSeries]:
    """The usage in scope of the last year and of the range asked for, at API prices."""
    async with snapshot(db_url) as session:
        ledger = await read_ledger(session, SPLITS, now=now)
        frame = overview_frame(ledger, query, await recorded_from(session, ledger, query.scope.origin))
        rows = [(axis, await store.step_amounts(session, axis, SPLITS, query.scope)) for axis in frame.axes]
        prices = await _read_prices(session, ledger, query.scope, [row for _, used in rows for row in used])
    readings = {axis.grain: _Reading(ledger, prices, axis, SPLITS, used) for axis, used in rows}
    return overview(frame, lambda stretch, grouping, fold: (
        readings[stretch.axis.grain].series(stretch.steps, grouping, fold=fold)))


# ---------------------------------------------------------------- price lists


@dataclass(frozen=True)
class _Prices:
    """What applies to every series of an answer: whose requests have amounts, and the price lists they were settled at.

    ``current`` names each host's version here, ``first`` the first list of each machine and host.
    """

    clock: LocalClock
    hosts: set[str]
    pending: int
    current: dict[str, str]
    first: dict[tuple[str, str], CatalogInUse]


def _settled(rows: Iterable[StepAmount]) -> dict[tuple[str, str], int]:
    """(machine, host) -> its first quarter hour with an amount in these rows. All measured here is this machine's."""
    local, own = measured_origins(), sync_context.node_id()
    starts: dict[tuple[str, str], int] = {}
    for row in rows:
        if row.settled_from is not None:
            who = (own if row.origin in local else row.origin, row.harness)
            starts[who] = min(row.settled_from, starts.get(who, row.settled_from))
    return starts


async def _read_prices(session: AsyncSession, ledger: Ledger, scope: UsageScope, rows: list[StepAmount]) -> _Prices:
    settled = _settled(rows)
    # Codex has prices even where nothing of it is priced yet.
    hosts = {host for _, host in settled} | {HarnessId.CODEX.value}
    if {row.harness for row in rows} - hosts:
        hosts |= await store.hosts_with_amounts(session)
    # Only local Codex work is waiting for this machine's pricer.
    waits = (scope.origin is None or scope.origin in measured_origins()) and scope.harness in (None, HarnessId.CODEX)
    prices = _Prices(ledger.clock, hosts, await pending_count(session) if waits else 0, {}, {})

    # Each host has its own price history. Only a local amount can name a current version.
    own = sync_context.node_id()
    codex, claude = (own, HarnessId.CODEX.value), (own, HarnessId.CLAUDE_CODE.value)
    if codex in settled and (catalogs := await store.catalogs_in_use(session)):
        prices.first[codex], latest = catalogs
        prices.current[HarnessId.CODEX.value] = latest.version
    if claude in settled:
        history = await asyncio.to_thread(claude_tariff.history)
        prices.first[claude] = _period(claude_tariff.first_catalog())
        prices.current[HarnessId.CLAUDE_CODE.value] = history.latest["version"]
    for origin, computer in ledger.computers.items():
        for host, period in imported_first_catalogs(computer).items():
            if (origin, host) in settled:
                prices.first[origin, host] = _period(period)
    return prices


def _period(period: dict[str, str]) -> CatalogInUse:
    # The import reader and the bundled catalog validate the timestamp before it is stored.
    since = parse_utc(period["in_use_from"])
    if since is None:
        raise ValueError("invalid first catalog timestamp")
    return CatalogInUse(period["version"], since)


def _first_catalogs(prices: _Prices, settled: dict[tuple[str, str], int]) -> list[PricingFirstCatalog]:
    """The first price lists that came into use after the first day with an amount."""
    notices = []
    for (origin, host), first in prices.first.items():
        since = int(first.since.timestamp())
        if (origin, host) in settled and prices.clock.day(settled[origin, host]) < prices.clock.day(since):
            notices.append(PricingFirstCatalog(
                origin=origin, harness=host, version=first.version, in_use_from=prices.clock.moment(since)))
    return notices


# ---------------------------------------------------------------- steps


class _Reading:
    """What the steps of one axis cost, in the groups of ``groupings``."""

    def __init__(
        self, ledger: Ledger, prices: _Prices, axis: StepAxis, groupings: Sequence[UsageSeriesGrouping],
        rows: list[StepAmount],
    ) -> None:
        self._prices, self._axis = prices, axis
        by_step: dict[int, list[StepAmount]] = defaultdict(list)
        for row in rows:
            by_step[row.step].append(row)
        self._rows = [by_step.get(step.key, []) for step in axis.steps]
        self._left_out = [{model_key(*who): count for who, count in _left_out(rows).items()} for rows in self._rows]
        self._amounts = {
            grouping: GroupedSteps(axis, ledger.palette(grouping), rows, place)
            for place, grouping in enumerate(groupings)
        }
        self._bucket = cache(self._make_bucket)  # a step that is in two series is made once
        self._facts = cache(self._read_facts)

    def series(self, steps: range, grouping: UsageSeriesGrouping, *, fold: bool) -> PricingUsageSeries:
        """These steps, by their place on the axis."""
        return PricingUsageSeries(
            buckets=[self._bucket(index, grouping, fold) for index in steps], **self._facts(steps))

    def _make_bucket(self, index: int, grouping: UsageSeriesGrouping, fold: bool) -> PricingUsageSeriesBucket:
        values = {key: _value(*sums) for key, sums in self._amounts[grouping].shown(index, fold=fold).items()}
        return PricingUsageSeriesBucket(
            start=self._axis.steps[index].label, values=values, unpriced=self._left_out[index])

    def _read_facts(self, steps: range) -> dict[str, Any]:
        """What a series of these steps says besides them, however it is split."""
        rows = [row for index in steps for row in self._rows[index]]
        prices, settled, own = self._prices, _settled(rows), sync_context.node_id()
        versions = [PricingCatalogVersion(harness=host, version=version)
                    for host, version in prices.current.items() if (own, host) in settled]
        return {
            "unpriced": [PricingUnpricedUsage(key=model_key(*who), harness=who[0], model=who[1] or None, requests=count)
                         for who, count in _left_out(rows).most_common()],
            "unpriced_hosts": sorted({row.harness for row in rows} - prices.hosts),
            "pending_requests": prices.pending,
            "catalog_version": next((each.version for each in versions if each.harness == HarnessId.CODEX), None),
            "catalog_versions": versions,
            "first_catalogs": _first_catalogs(prices, settled),
        }


def _value(amount_pico_usd: int | None, priced: int, unpriced: int, assumed_tier: int) -> dict[str, Any]:
    """The fields of a PricingUsageSeriesValue."""
    return {
        # Added up in whole units; only the sum becomes a decimal.
        "amount_usd": None if amount_pico_usd is None else Decimal(amount_pico_usd).scaleb(-_PICO_DIGITS),
        "priced_requests": priced, "unpriced_requests": unpriced, "assumed_tier_requests": assumed_tier,
    }


def _left_out(rows: Iterable[StepAmount]) -> Counter[tuple[str, str]]:
    """(host, model) -> its requests without an amount, for those that have any."""
    counts: Counter[tuple[str, str]] = Counter()
    for row in rows:
        if row.unpriced:
            counts[row.harness, row.model] += row.unpriced
    return counts
