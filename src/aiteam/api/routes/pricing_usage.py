"""What recorded usage costs at API prices, over time: the overview page's amounts.

Apart from /api/usage, which speaks in tokens only, and from aiteam.api.routes.pricing,
which never reads a usage table.
"""

from collections.abc import Iterable
from datetime import datetime

from fastapi import APIRouter, Depends

from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIResponse
from aiteam.api.series_query import overview_query, series_query
from aiteam.clock import utc_now
from aiteam.services import pricing_refresh, pricing_usage_series
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    HarnessId,
    OverviewQuery,
    PricingUnpricedUsage,
    PricingUsageSeries,
    RouteSurface,
    SeriesQuery,
    UsageOverview,
)

router = APIRouter(prefix="/api/pricing", tags=["pricing"])
# Sync face of these routes (aiteam.sync.surface): the sums travel with the sessions they belong to.
ROUTE_SURFACE = RouteSurface.session()


@router.get("/usage-series", response_model=APIResponse[PricingUsageSeries])
async def get_pricing_usage_series(
    query: SeriesQuery = Depends(series_query),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[PricingUsageSeries]:
    """用量随时间折算成多少钱（API 等值估算，不是实际账单），参数、每一步与分组键同 /api/usage/series。

    每次请求的金额在入库时算好，这里只按发生的时刻归到本机的天或小时，额度重置不影响。没有金额的
    请求单独按模型计数，金额为空而不是 0；还在计价的次数与最早一份价格表的起用时刻同层返回。
    读取金额时可触发后台价目检查。本次响应不等下载，也不重新计算已入账的金额。
    """
    now = utc_now()
    series = await pricing_usage_series.pricing_usage_series(repo.db_url, query, now=now)
    _look_for_prices(series.unpriced, now)
    return APIResponse(data=series)


@router.get("/usage-overview", response_model=APIResponse[UsageOverview[PricingUsageSeries]])
async def get_pricing_usage_overview(
    query: OverviewQuery = Depends(overview_query),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageOverview[PricingUsageSeries]]:
    """用量概览一屏的全部金额，出自同一次读库，参数、分段、每一步与分组键同 /api/usage/overview。

    每一份与 /api/pricing/usage-series 的返回同形，金额的含义、没有金额的请求与后台价目检查也同它。
    """
    now = utc_now()
    overview = await pricing_usage_series.pricing_usage_overview(repo.db_url, query, now=now)
    _look_for_prices([*overview.year.model.unpriced, *overview.range.model.unpriced], now)
    return APIResponse(data=overview)


def _look_for_prices(unpriced: Iterable[PricingUnpricedUsage], now: datetime) -> None:
    """Have the price tables checked in the background, these models first in mind; the answer does not wait."""
    named = [(row.harness, row.model) for row in unpriced if row.model]
    pricing_refresh.request_refresh(
        None, (model for harness, model in named if harness == HarnessId.CODEX),
        claude_models=(model for harness, model in named if harness == HarnessId.CLAUDE_CODE),
        now=now,
    )
