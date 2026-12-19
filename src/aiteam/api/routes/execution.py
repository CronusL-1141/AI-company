"""Execution lanes (docs/subagent-execution-lanes-design.md §6.6): read-only.

The routes check parameters and call aiteam.services.execution_lanes; the counting
happens there and in SQL. Lists are paged and carry summary fields only; one lane's
prompt and report heads come from the detail route.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from aiteam.api.deps import get_repository
from aiteam.clock import ensure_utc
from aiteam.services import execution_lanes
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    LANE_PAGE_DEFAULT,
    LANE_PAGE_MAX,
    LANE_WINDOW_MAX_SECONDS,
    SESSION_RUNS_PAGE_DEFAULT,
    SESSION_RUNS_PAGE_MAX,
    ExecutionLanes,
    HarnessId,
    LaneDetail,
    RouteSurface,
    SessionRunsPage,
)

router = APIRouter(tags=["execution"])
# Sync face of these routes (aiteam.sync.surface): reads of what the node's sessions recorded.
ROUTE_SURFACE = RouteSurface.session()


def _window(start: datetime | None, end: datetime | None, span: str) -> tuple[datetime | None, datetime | None]:
    if span == "all":
        if start is not None or end is not None:
            raise HTTPException(status_code=422, detail="span=all takes no start or end")
        return None, None
    if (start is None) != (end is None):
        raise HTTPException(status_code=422, detail="start and end go together")
    if start is None or end is None:
        return None, None
    start, end = ensure_utc(start), ensure_utc(end)
    if end <= start:
        raise HTTPException(status_code=422, detail="end must be after start")
    if end - start > timedelta(seconds=LANE_WINDOW_MAX_SECONDS):
        raise HTTPException(status_code=422, detail="a window spans at most 24 hours (span=all: whole session)")
    return start, end


@router.get("/api/execution/lanes", response_model=ExecutionLanes)
async def list_execution_lanes(
    session_id: str = Query(..., min_length=1, max_length=100, description="会话 id"),
    start: datetime | None = Query(None, description="时间窗起点（UTC），与 end 成对"),
    end: datetime | None = Query(None, description="时间窗终点（UTC），跨度不超过 24 小时"),
    span: Literal["window", "all"] = Query("window", description="all：整个会话，不带 start/end"),
    harness: HarnessId | None = Query(None, description="只看这个宿主的泳道"),
    live_only: bool = Query(False, description="只看运行中与无活动的泳道"),
    finished_only: bool = Query(
        False, description="只看已收工的子 agent（交卷或结束，不含 Leader），与总览的已收工数同口径；"
                           "不与 live_only 同用"),
    limit: int = Query(LANE_PAGE_DEFAULT, ge=1, le=LANE_PAGE_MAX),
    cursor: str | None = Query(None, max_length=512),
    repo: StorageRepository = Depends(get_repository),
) -> ExecutionLanes:
    """一个会话在时间窗内的泳道：Leader 与子 agent 的活动桶、标记与摘要，按派工时间分页。"""
    window_start, window_end = _window(start, end, span)
    if live_only and finished_only:
        raise HTTPException(status_code=422, detail="live_only and finished_only exclude each other")
    query = execution_lanes.LaneQuery(
        session_id=session_id, start=window_start, end=window_end, span_all=span == "all",
        harness=harness, live_only=live_only, finished_only=finished_only, limit=limit, cursor=cursor,
    )
    try:
        result = await execution_lanes.session_lanes(repo.db_url, query)
    except execution_lanes.CursorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' has no agents")
    return result


@router.get("/api/execution/lanes/{agent_id}", response_model=LaneDetail)
async def get_execution_lane(
    agent_id: str,
    repo: StorageRepository = Depends(get_repository),
) -> LaneDetail:
    """一条泳道的全程：派工与最后一次交卷的正文前段、工作段、四层用量与上下文水位。"""
    detail = await execution_lanes.lane_detail(repo.db_url, agent_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Lane '{agent_id}' not found")
    return detail


@router.get("/api/projects/{project_id}/session-runs", response_model=SessionRunsPage)
async def list_project_session_runs(
    project_id: str,
    limit: int = Query(SESSION_RUNS_PAGE_DEFAULT, ge=1, le=SESSION_RUNS_PAGE_MAX),
    cursor: str | None = Query(None, max_length=512),
    only_with_subagents: bool = Query(False, description="只看有子 agent 的行"),
    repo: StorageRepository = Depends(get_repository),
) -> SessionRunsPage:
    """项目的历史团队行（会话、workflow 与其他团队），新的在前；会话行带子 agent 数、活跃时长、用量与活动条。"""
    project = await repo.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
    try:
        return await execution_lanes.project_session_runs(
            repo.db_url, project_id, limit=limit, cursor=cursor, only_with_subagents=only_with_subagents,
            root_path=project.root_path or "",
        )
    except execution_lanes.CursorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
