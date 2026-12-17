"""The parameters of a series over time: one set for usage and for what it costs.

The overview page puts the two answers side by side by step and group key, so what the
steps and groups are is asked for in one way (docs/usage-overview-design.md §5).
"""

from __future__ import annotations

from fastapi import HTTPException, Query

from aiteam.storage.partition import IMPORT_PREFIX
from aiteam.types import (
    USAGE_SERIES_SPANS,
    USAGE_UNASSIGNED,
    HarnessId,
    SeriesQuery,
    UsageScope,
    UsageSeriesGrain,
    UsageSeriesGrouping,
)


async def series_query(
    grain: UsageSeriesGrain = Query(UsageSeriesGrain.DAY, description="一步多长：day 本机一天 / hour 本机一小时"),
    span: int = Query(365, description="最近多少步，含当前这一步：day 取 7/30/90/365，hour 取 24/48/72"),
    group_by: UsageSeriesGrouping = Query(
        UsageSeriesGrouping.MODEL, description="拆分方式：model / project / node（设备）/ none",
    ),
    fold: bool = Query(
        True, description="请求数排在前 7 之外的是否并成一组「other」；false 时每个模型、项目或设备都有自己的数",
    ),
    project_id: str = Query("", max_length=64, description=f"只看这个项目；{USAGE_UNASSIGNED}=未归属项目；留空=全部"),
    origin: str | None = Query(
        None, max_length=len(IMPORT_PREFIX) + 64, description="只看指定的同步或导入电脑，空串为无来源标记，不传为全部",
    ),
    harness: HarnessId | None = Query(None, description="只看这个宿主的用量，不传为全部"),
) -> SeriesQuery:
    """A dependency: the query these parameters ask for, or 400 for a length the series does not come in."""
    allowed = USAGE_SERIES_SPANS[grain]
    if span not in allowed:
        raise HTTPException(status_code=400, detail=f"grain={grain} 的 span 只能是 {'、'.join(map(str, allowed))}")
    return SeriesQuery(grain, span, group_by, UsageScope(project_id or None, origin, harness), fold)
