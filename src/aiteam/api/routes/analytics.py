"""AI Team OS — Data analytics routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from aiteam.api.deps import get_scoped_repository
from aiteam.storage.repository import StorageRepository
from aiteam.types import RouteSurface

router = APIRouter(prefix="/api/analytics", tags=["analytics"])
# Sync face of these routes (aiteam.sync.surface): Statistics over session activity.
ROUTE_SURFACE = RouteSurface.session()

TOP_AGENTS = 5


@router.get("/tool-usage")
async def get_tool_usage(
    team_id: str | None = Query(None),
    project_id: str | None = Query(None, description="Project filter, intersected with header and team scope"),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> dict[str, Any]:
    """Tool usage distribution statistics."""
    data = await repo.count_activities_by_tool(team_id=team_id, project_id=project_id or None)
    return {"success": True, "data": data}


@router.get("/agent-productivity")
async def get_agent_productivity(
    team_id: str | None = Query(None),
    project_id: str | None = Query(None, description="Project filter, intersected with header and team scope"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=9_223_372_036_854_775_807),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> dict[str, Any]:
    """Agent ranking, bounded in SQL; totals cover the entire matching scope."""
    data = await repo.get_agent_productivity(
        team_id=team_id, project_id=project_id or None, limit=limit, offset=offset,
    )
    summary = await repo.get_agent_productivity_summary(team_id=team_id, project_id=project_id or None)
    return {"success": True, "data": data, **summary, "limit": limit, "offset": offset}


@router.get("/timeline")
async def get_activity_timeline(
    team_id: str | None = Query(None),
    hours: int = Query(24, ge=1, le=168),
    project_id: str | None = Query(None, description="Project filter, intersected with header and team scope"),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> dict[str, Any]:
    """Activity timeline (aggregated by hour)."""
    data = await repo.get_activity_timeline(team_id=team_id, hours=hours, project_id=project_id or None)
    return {"success": True, "data": data}


@router.get("/efficiency")
async def get_efficiency_metrics(
    team_id: str | None = Query(None),
    project_id: str | None = Query(None, description="Project filter, intersected with header and team scope"),
    utilization_limit: int | None = Query(
        None, ge=0, le=100, description="Rows of agent_utilization, most active first; absent: every agent",
    ),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> dict[str, Any]:
    """Task completion, tool calls per completed task, and the densest agents' activity.

    ``agent_utilization`` grows with every agent ever observed: callers that do not read
    it pass ``utilization_limit=0``.
    """
    scope = {"team_id": team_id, "project_id": project_id or None}
    task_stats = await repo.get_task_completion_stats(**scope)
    total_activities = (await repo.get_agent_productivity_summary(**scope))["total_activities"]
    completed = task_stats["completed_tasks"]
    utilization = (
        [] if utilization_limit == 0 else await repo.get_agent_utilization(**scope, limit=utilization_limit)
    )
    return {
        "success": True,
        "data": {
            "task_completion": task_stats,
            "avg_tools_per_task": round(total_activities / completed, 2) if completed > 0 else None,
            "agent_utilization": utilization,
            "top_agents": await repo.get_agent_utilization(**scope, limit=TOP_AGENTS, by_rate=True),
        },
    }


@router.get("/team-overview")
async def get_team_overview(
    team_id: str = Query(...),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> dict[str, Any]:
    """Team overall statistics overview."""
    # Tool distribution
    tool_dist = await repo.count_activities_by_tool(team_id=team_id)

    # Agent productivity
    productivity = await repo.get_agent_productivity(team_id=team_id)

    # Active agent count
    agents = await repo.list_agents(team_id)
    active_agents = [a for a in agents if a.status.value == "busy"]

    # Total activity count
    total_activities = sum(p["activity_count"] for p in productivity)

    return {
        "success": True,
        "data": {
            "total_activities": total_activities,
            "total_agents": len(agents),
            "active_agents": len(active_agents),
            "tool_distribution": tool_dist,
            "agent_productivity": productivity,
        },
    }
