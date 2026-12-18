"""AI Team OS - the overview: what the Dashboard's side rail and overview page show."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from aiteam.api.deps import get_repository
from aiteam.clock import utc_now
from aiteam.services.overview import overview
from aiteam.storage.repository import StorageRepository
from aiteam.types import Overview, RouteSurface

router = APIRouter(tags=["overview"])
# Sync face of these routes (aiteam.sync.surface): reads of this node's sessions and the task wall.
ROUTE_SURFACE = RouteSurface.session()


@router.get("/api/overview", response_model=Overview)
async def get_overview(repo: StorageRepository = Depends(get_repository)) -> Overview:
    """总览与侧栏：项目与任务计数、在跑的会话与在做什么、卡住的、接下来与刚做完；读不到的那一项为空，不是 0。"""
    return await overview(repo, utc_now())
