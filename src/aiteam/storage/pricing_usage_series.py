"""SQL reads behind what usage over time costs (aiteam.services.pricing_usage_series).

A row of usage_time_buckets and the row of pricing_usage_buckets under the same key are read
together: project and host are the usage row's, the amount is the other's, and the requests
without one are the difference. Nothing is priced here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.local_steps import StepAxis
from aiteam.storage.models import PricingCatalogPeriodModel, PricingUsageBucketModel, UsageTimeBucketModel
from aiteam.storage.pricing_usage_buckets import SAME_CELL
from aiteam.storage.usage_series import GROUP_COLUMNS, PROJECT, in_scope, read_rows, step_key
from aiteam.types import UsageScope, UsageSeriesGrouping

_Usage, _Cost, _Period = UsageTimeBucketModel, PricingUsageBucketModel, PricingCatalogPeriodModel


class StepAmount(NamedTuple):
    """What a host's model came to on one machine, in one step and one group of each grouping.

    ``sums`` are the amount in 10^-12 dollars (null without any), then the requests with one,
    without one and priced at an assumed tier. ``settled_from`` is the first quarter hour with
    a priced request.
    """

    step: int
    harness: str
    groups: tuple[str | None, ...]
    model: str
    origin: str
    sums: tuple[int | None, ...]
    settled_from: int | None

    @property
    def unpriced(self) -> int:
        return self.sums[2]


class CatalogInUse(NamedTuple):
    version: str
    since: datetime


async def step_amounts(
    session: AsyncSession, axis: StepAxis, groupings: Sequence[UsageSeriesGrouping], scope: UsageScope,
) -> list[StepAmount]:
    """What each step of the axis costs, by host, the groups of all ``groupings``, model and machine."""
    groups = [GROUP_COLUMNS[grouping] for grouping in groupings]
    key = (step_key(axis, _Usage.bucket_epoch), _Usage.harness, *groups, _Usage.model, _Usage.origin_node)
    priced = func.coalesce(_Cost.priced_requests, 0)
    rows = await read_rows(
        session, select(
            *key, func.sum(_Cost.amount_pico_usd), func.sum(priced),
            # The recorder prices a response a moment before it counts it: never less than none.
            func.sum(func.max(_Usage.requests - priced, 0)),
            func.sum(func.coalesce(_Cost.assumed_tier_requests, 0)),
            func.min(case((priced > 0, _Usage.bucket_epoch))),
        ).select_from(_Usage).outerjoin(_Cost, SAME_CELL)
        .where(_Usage.bucket_epoch >= axis.start, _Usage.bucket_epoch < axis.end,
               in_scope(scope, PROJECT, _Usage.origin_node, _Usage.harness))
        .group_by(*key)
    )
    end = 2 + len(groups)
    return [StepAmount(row[0], row[1], row[2:end], row[end], row[end + 1], row[end + 2:-1], row[-1]) for row in rows]


async def hosts_with_amounts(session: AsyncSession) -> set[str]:
    """The hosts any of whose usage, whenever and wherever, has an amount."""
    return set(await session.scalars(
        select(_Usage.harness).join(_Cost, SAME_CELL).where(_Cost.priced_requests > 0).distinct()))


async def catalogs_in_use(session: AsyncSession) -> tuple[CatalogInUse, CatalogInUse] | None:
    """The first price catalog noted here and the latest; None before any."""
    async def first_by(order: Any) -> CatalogInUse | None:
        row = (await session.execute(select(_Period.version, _Period.in_use_from).order_by(order).limit(1))).first()
        return None if row is None else CatalogInUse(*row)

    first, latest = await first_by(_Period.in_use_from), await first_by(_Period.in_use_from.desc())
    return None if first is None or latest is None else (first, latest)
