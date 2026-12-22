"""The parameters of usage over time: one set for usage and for what it costs.

The overview page puts the two answers side by side by step and group key, so what the
steps and groups are is asked for in one way (docs/usage-overview-design.md §5).
"""

from __future__ import annotations

from datetime import date

from fastapi import Depends, HTTPException, Query

from aiteam.clock import utc_now
from aiteam.local_steps import LocalClock
from aiteam.storage.partition import IMPORT_PREFIX
from aiteam.types import (
    USAGE_SERIES_SPANS,
    USAGE_UNASSIGNED,
    DayRange,
    HarnessId,
    OverviewQuery,
    RangePreset,
    SeriesQuery,
    UsageScope,
    UsageSeriesGrain,
    UsageSeriesGrouping,
)

# Before any host that reports usage existed: a day earlier than this is a typing mistake.
EARLIEST_DAY = date(2020, 1, 1)


async def usage_scope(
    project_id: str = Query("", max_length=64, description=f"只看这个项目；{USAGE_UNASSIGNED}=未归属项目；留空=全部"),
    origin: str | None = Query(
        None, max_length=len(IMPORT_PREFIX) + 64, description="只看指定的同步或导入电脑，空串为无来源标记，不传为全部",
    ),
    harness: HarnessId | None = Query(None, description="只看这个宿主的用量，不传为全部"),
) -> UsageScope:
    """A dependency: whose usage these parameters ask for."""
    return UsageScope(project_id or None, origin, harness)


async def series_query(
    grain: UsageSeriesGrain = Query(UsageSeriesGrain.DAY, description="一步多长：day 本机一天 / hour 本机一小时"),
    span: int = Query(365, description="最近多少步，含当前这一步：day 取 7/30/90/365，hour 取 24/48/72"),
    group_by: UsageSeriesGrouping = Query(
        UsageSeriesGrouping.MODEL, description="拆分方式：model / project / node（设备）/ none",
    ),
    fold: bool = Query(
        True, description="请求数排在前 7 之外的是否并成一组「other」；false 时每个模型、项目或设备都有自己的数",
    ),
    scope: UsageScope = Depends(usage_scope),
) -> SeriesQuery:
    """A dependency: the query these parameters ask for, or 400 for a length the series does not come in."""
    allowed = USAGE_SERIES_SPANS[grain]
    if span not in allowed:
        raise _refused(f"grain={grain} 的 span 只能是 {'、'.join(map(str, allowed))}")
    return SeriesQuery(grain, span, group_by, scope, fold)


async def overview_query(
    preset: RangePreset | None = Query(
        None, alias="range",
        description="数哪一段：24h / 7d / 30d / 1y / all（从最早有记录的那天起），都到现在为止；不传为 30d",
    ),
    first_day: date | None = Query(
        None,
        description="自选一段的第一天，含当天：服务所在机器的本地日期 YYYY-MM-DD，与 last_day 成对，与 range 二选一",
    ),
    last_day: date | None = Query(None, description="自选一段的最后一天，含当天，不晚于今天"),
    scope: UsageScope = Depends(usage_scope),
) -> OverviewQuery:
    """A dependency: the range these parameters name, or 400 for days there is no answer for."""
    if first_day is None and last_day is None:
        return OverviewQuery(preset or RangePreset.LAST_30_DAYS, scope)
    if preset is not None:
        raise _refused("range 与 first_day、last_day 二选一，不能同时给")
    return OverviewQuery(_chosen_days(first_day, last_day), scope)


def _chosen_days(first: date | None, last: date | None) -> DayRange:
    """The days between the two. One without a record is a step that says so; one still to come has no answer."""
    if first is None or last is None:
        raise _refused("first_day 与 last_day 要成对给，现在只有其中一个")
    if first > last:
        raise _refused(f"first_day（{first}）晚于 last_day（{last}）")
    if first < EARLIEST_DAY:
        raise _refused(f"first_day（{first}）太早，最早可以从 {EARLIEST_DAY} 起")
    today = LocalClock().date_at(int(utc_now().timestamp()))
    if last > today:
        raise _refused(f"last_day（{last}）还没到，服务所在机器的今天是 {today}")
    return DayRange(first, last)


def _refused(reason: str) -> HTTPException:
    return HTTPException(status_code=400, detail=reason)
