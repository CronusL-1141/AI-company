"""SQL reads behind what usage over time costs (aiteam.services.pricing_usage_series).

A row of usage_time_buckets and the row of pricing_usage_buckets under the same key are read
together: project and host are the usage row's, the amount is the other's, and the requests
without one are the difference. Nothing is priced here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.local_steps import StepAxis
from aiteam.storage.models import PricingCatalogPeriodModel, PricingUsageBucketModel, UsageTimeBucketModel
from aiteam.storage.pricing_usage_buckets import SAME_CELL
from aiteam.storage.usage_series import GROUP_COLUMNS, PROJECT, in_scope, step_key
from aiteam.types import UsageScope, UsageSeriesGrouping

_Usage, _Cost, _Period = UsageTimeBucketModel, PricingUsageBucketModel, PricingCatalogPeriodModel


class StepAmount(NamedTuple):
    """One model's amount within one group and step of one host; ``amount_pico_usd`` is null without any."""

    step: int
    harness: str
    group: str | None
    model: str
    amount_pico_usd: int | None
    priced: int
    unpriced: int
    assumed_tier: int


class CatalogInUse(NamedTuple):
    version: str
    since: datetime


async def step_amounts(
    session: AsyncSession, axis: StepAxis, grouping: UsageSeriesGrouping, scope: UsageScope,
) -> list[StepAmount]:
    """What each step of the axis costs, by host, group and model."""
    key = (step_key(axis, _Usage.bucket_epoch), _Usage.harness, GROUP_COLUMNS[grouping], _Usage.model)
    priced = func.coalesce(_Cost.priced_requests, 0)
    rows = await session.execute(
        select(
            *key, func.sum(_Cost.amount_pico_usd), func.sum(priced),
            # The recorder prices a response a moment before it counts it: never less than none.
            func.sum(func.max(_Usage.requests - priced, 0)),
            func.sum(func.coalesce(_Cost.assumed_tier_requests, 0)),
        ).select_from(_Usage).outerjoin(_Cost, SAME_CELL)
        .where(_Usage.bucket_epoch >= axis.start, _Usage.bucket_epoch < axis.end,
               in_scope(scope, PROJECT, _Usage.origin_node, _Usage.harness))
        .group_by(*key)
    )
    return [StepAmount(*row) for row in rows]


async def hosts_with_amounts(session: AsyncSession) -> set[str]:
    """The hosts any of whose usage, whenever and wherever, has an amount."""
    return set(await session.scalars(
        select(_Usage.harness).join(_Cost, SAME_CELL).where(_Cost.priced_requests > 0).distinct()))


async def first_settled(
    session: AsyncSession, axis: StepAxis, scope: UsageScope,
) -> dict[tuple[str, str], int]:
    """The earliest priced quarter per computer and host in the current selection."""
    rows = await session.execute(
        select(_Usage.origin_node, _Usage.harness, func.min(_Usage.bucket_epoch)).join_from(
            _Usage, _Cost, SAME_CELL,
        ).where(
            _Cost.priced_requests > 0,
            _Usage.bucket_epoch >= axis.start, _Usage.bucket_epoch < axis.end,
            in_scope(scope, PROJECT, _Usage.origin_node, _Usage.harness),
        ).group_by(_Usage.origin_node, _Usage.harness))
    return {(origin, host): epoch for origin, host, epoch in rows}


async def catalogs_in_use(session: AsyncSession) -> tuple[CatalogInUse, CatalogInUse] | None:
    """The first price catalog noted here and the latest; None before any."""
    async def first_by(order: Any) -> CatalogInUse | None:
        row = (await session.execute(select(_Period.version, _Period.in_use_from).order_by(order).limit(1))).first()
        return None if row is None else CatalogInUse(*row)

    first, latest = await first_by(_Period.in_use_from), await first_by(_Period.in_use_from.desc())
    return None if first is None or latest is None else (first, latest)
