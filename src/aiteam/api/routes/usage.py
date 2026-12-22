"""AI Team OS — token 用量归因只读端点（docs/token-attribution-v1-design.md 阶段 2 / 5）。

覆盖率与归因两个端点、一个 MCP 工具、``os_health_check`` 的摘要行，全部走
``StorageRepository.aggregate_token_attribution`` / ``usage_coverage_report``
这同一对方法。分母一旦有第二个实现，两处就会在某次改动之后悄悄给出不同的覆盖率，
而且没有任何东西会报错。

``/overview`` 是「用量概览」页的取数口，一次给齐一屏；``/series`` 只给一种拆分、固定
长度的一段，给项目浮窗这类只看一眼的地方用。两者都是分时账本按本机的天或小时汇总，数值与
每一步的状态、各宿主的计量起点同层返回（docs/usage-overview-design.md §5）。

**只读**：本模块不写任何表，也不触发任何采集。按需触发、零新增守护（P3）。
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIResponse
from aiteam.api.series_query import overview_query, series_query
from aiteam.clock import utc_now
from aiteam.services import usage_series
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    AttributionScope,
    DispatchPopulation,
    OverviewQuery,
    RouteSurface,
    SeriesQuery,
    TokenAttribution,
    TokenMetric,
    UsageCoverageReport,
    UsageOverview,
    UsageSeries,
)

router = APIRouter(prefix="/api/usage", tags=["usage"])
# Sync face of these routes (aiteam.sync.surface): Token usage measured on the node the session runs on.
ROUTE_SURFACE = RouteSurface.session()


def _window(days: int) -> tuple[object, object]:
    """把 days 折成 (since, until)；0 = 不设窗（全部历史）。

    窗口落在 ``created_at`` 上（见 repository._apply_created_window）—— 按测量时间
    落窗会让没测过的行从分母里消失，覆盖率恒等于 100%。
    """
    if days <= 0:
        return None, None
    now = utc_now()
    return now - timedelta(days=days), now


@router.get("/coverage")
async def get_usage_coverage(
    days: int = Query(0, ge=0, le=3650, description="回看天数；0 = 全部历史"),
    repo: StorageRepository = Depends(get_repository),
) -> dict:
    """覆盖率向量 —— 矩阵各行 + 各跳 C_hop。零 token 数值，只有分子分母。

    刻意**不吃隐式项目作用域**：agents 表是跨项目共享的，而覆盖率要回答的是"这套
    观测链健不健康"，按当前 cwd 悄悄裁一刀会让同一个问题在不同目录下得到不同答案。
    要按项目看，走 ``/attribution?scope=project&scope_id=...``。
    """
    since, until = _window(days)
    report: UsageCoverageReport = await repo.usage_coverage_report(since=since, until=until)
    return {"success": True, "data": report.model_dump(mode="json")}


@router.get("/attribution")
async def get_token_attribution(
    metric: str = Query(
        TokenMetric.USAGE_SUM.value,
        description="token 口径；当前只支持 usage_sum（ctx_last 无四层分解）",
    ),
    scope: str = Query(
        AttributionScope.PROJECT.value,
        description="归因层级：project / session / workflow_run / agent / task",
    ),
    scope_id: str = Query("", description="该层级的 id；留空 = 不按此维度过滤（全库）"),
    population: str = Query(
        DispatchPopulation.SUBAGENT.value,
        description="派工路径：subagent / leader_session（两者量级差数量级，必须分列）",
    ),
    days: int = Query(0, ge=0, le=3650, description="回看天数；0 = 全部历史"),
    repo: StorageRepository = Depends(get_repository),
) -> dict:
    """按 scope 聚合四层用量，与分子、分母、未归因分类同层返回。

    响应体里**没有合计字段**，任何参数组合下都拿不到孤立总量：四层实测 95.6% 是
    cache_read，只报总量等于只报缓存读取量（§1.2 / §2.5）。
    """
    try:
        parsed_metric = TokenMetric(metric)
        parsed_scope = AttributionScope(scope)
        parsed_population = DispatchPopulation(population)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    since, until = _window(days)
    try:
        result: TokenAttribution = await repo.aggregate_token_attribution(
            metric=parsed_metric,
            scope=parsed_scope,
            scope_id=scope_id,
            population=parsed_population,
            since=since,
            until=until,
        )
    except ValueError as exc:
        # ctx_last / workflow_self_report 这类"结构上进不来"的请求在这里被挡下，
        # 错误信息本身带着原因 —— 把知识放在拒绝路径上，比放在注释里更难被绕过。
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"success": True, "data": result.model_dump(mode="json")}


@router.get("/series", response_model=APIResponse[UsageSeries])
async def get_usage_series(
    query: SeriesQuery = Depends(series_query),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageSeries]:
    """用量随时间的走势：分时账本按本机的天或小时汇总（docs/usage-overview-design.md §5）。

    四层分列、没有合计字段；每一步带状态，分得开「没用」「没测到」「只测到一部分」
    「还没开始记录」。按日期累计，与额度窗口和重置无关。天与小时按服务所在机器的时区划，
    返回的就是本地日期与本地钟点，调用方不要再换算。
    """
    return APIResponse(data=await usage_series.usage_series(repo.db_url, query, now=utc_now()))


@router.get("/overview", response_model=APIResponse[UsageOverview[UsageSeries]])
async def get_usage_overview(
    query: OverviewQuery = Depends(overview_query),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[UsageOverview[UsageSeries]]:
    """用量概览一屏的全部用量，出自同一次读库（docs/usage-overview-design.md §5）。

    近一年按天，加选中的一段：只有一天或最近 24 小时按小时，其余按天，可以早于近一年。两段各按
    模型与按项目拆分，选中的一段另有一份每个项目都单列。每一份与 /api/usage/series 的返回同形；
    同一段日期在哪一份里加起来都相等。按小时看今天时，还没到的钟点也在，状态是 upcoming。
    """
    return APIResponse(data=await usage_series.usage_overview(repo.db_url, query, now=utc_now()))
