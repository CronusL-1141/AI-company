"""Only this machine's explicit desktop settings. These actions never enter the sync ledger."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request

from aiteam.api.schemas import APIResponse
from aiteam.api.service_identity import BUILD_ID, service_database
from aiteam.desktop import settings
from aiteam.desktop.layout import PackageError
from aiteam.types import AdapterRequest, AdapterResult, DesktopLoginRequest, RouteSurface

router = APIRouter(prefix="/api/settings/desktop", tags=["settings"])
ROUTE_SURFACE = RouteSurface.local()


@router.get("")
async def desktop_settings(request: Request) -> APIResponse[dict]:
    try:
        result = await asyncio.to_thread(settings.snapshot, service_database(request), BUILD_ID)
    except OSError:
        raise HTTPException(status_code=409, detail="无法读取桌面安装记录，请核对目录是否可用。") from None
    return APIResponse(data=result)


@router.post("/resident")
async def desktop_login(request: Request, body: DesktopLoginRequest) -> APIResponse[dict]:
    try:
        result = await asyncio.to_thread(
            settings.change_login, body.enabled, database=service_database(request), running_build=BUILD_ID,
        )
    except PackageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError:
        raise HTTPException(status_code=409, detail="无法交给系统服务管理器，请刷新状态后重试。") from None
    return APIResponse(data=result)


@router.post("/adapter")
async def desktop_adapter(request: Request, body: AdapterRequest) -> APIResponse[AdapterResult]:
    try:
        result = await asyncio.to_thread(
            settings.operate, body.host, body.root, body.action, dry_run=body.dry_run,
            database=service_database(request),
        )
    except PackageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError:
        raise HTTPException(status_code=409, detail="配置目录无法访问。请核对所选路径和权限。") from None
    return APIResponse(data=result)
