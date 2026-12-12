"""Explicit local session requests, their history and this machine's switch."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from aiteam.api import session_launch
from aiteam.api.deps import get_repository
from aiteam.api.language import resolve_language
from aiteam.api.schemas import APIListResponse, APIResponse
from aiteam.api.session_launch import settings, windows
from aiteam.api.session_launch.requests import LaunchRequest, SessionLaunchView, reject, resolve
from aiteam.api.session_launch.views import view
from aiteam.api.wake_push.entry import CC_SESSION_HEADER, CODEX_SESSION_HEADER
from aiteam.clock import utc_now
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchSource, LaunchStatus, RouteSurface

router = APIRouter(prefix="/api", tags=["session launch"])
ROUTE_SURFACE = RouteSurface.local()

_UNAVAILABLE = {
    "non_loopback": "API 监听了非回环地址，拉起会话不可用。",
    "sync_node": "多机同步节点暂不支持拉起会话。",
    "multi_worker": "多 worker 进程暂不支持拉起会话。",
    "platform_unsupported": "本平台暂不支持拉起会话。",
}


class LaunchSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_enabled: StrictBool


def _source(request: Request) -> tuple[LaunchSource, str]:
    headers = request.headers
    cc = headers.get(CC_SESSION_HEADER, "")
    codex = headers.get(CODEX_SESSION_HEADER, "")
    via_mcp = headers.get("x-aiteam-launch-caller") == "mcp"
    if not (cc or codex or via_mcp):
        return "local", ""
    if not settings.agent_enabled():
        reject("switched_off", "已关闭 agent 拉起新会话的开关。", 403)
    if cc and codex:
        reject("source_ambiguous", "请只指定一个发起宿主。")
    if cc or (not codex and "x-cc-config-dir" in headers):
        return "claude", cc
    return "codex", ""


@router.post("/session-launches")
async def create_launch(
    body: LaunchRequest, request: Request, repo: StorageRepository = Depends(get_repository),
) -> APIResponse[SessionLaunchView]:
    if reason := settings.unavailable_reason():
        reject(reason, _UNAVAILABLE.get(reason, "拉起会话暂不可用。"), 503)
    source, sender = _source(request)
    row, language = await resolve(body, repo, source, sender)
    saved = await session_launch.launch(SessionLaunchStore(repo.db_url), row, language=language, focus=body.focus)
    return APIResponse(data=view(saved, language))


@router.get("/session-launches")
async def list_launches(
    project_id: str = "", status: LaunchStatus | None = None, limit: int = Query(50, ge=1, le=200),
    repo: StorageRepository = Depends(get_repository),
) -> APIListResponse[SessionLaunchView]:
    rows = await SessionLaunchStore(repo.db_url).list(project_id=project_id, status=status or "", limit=limit)
    language = (await resolve_language())["effective"]
    return APIListResponse(data=[view(row, language) for row in rows], total=len(rows))


@router.get("/session-launches/{launch_id}")
async def get_launch(
    launch_id: str, repo: StorageRepository = Depends(get_repository),
) -> APIResponse[SessionLaunchView]:
    row = await SessionLaunchStore(repo.db_url).get(launch_id)
    if row is None:
        raise HTTPException(404, detail="找不到这条拉起记录。")
    return APIResponse(data=view(row, (await resolve_language())["effective"]))


async def _report(repo: StorageRepository) -> APIResponse[dict]:
    reason = settings.unavailable_reason()
    methods = dict.fromkeys(("orca", "terminal", "manual"), reason) if reason else await windows.availability()
    counts = await SessionLaunchStore(repo.db_url).counts(utc_now() - timedelta(hours=24))
    return APIResponse(data={
        "agent_enabled": settings.agent_enabled(), "available": reason is None, "reason": reason or "",
        "methods": methods, "counts_24h": counts,
    })


@router.get("/settings/session-launch")
async def launch_settings(repo: StorageRepository = Depends(get_repository)) -> APIResponse[dict]:
    return await _report(repo)


@router.put("/settings/session-launch")
async def update_launch_settings(
    body: LaunchSwitch, repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    try:
        await settings.store(body.agent_enabled)
    except OSError as exc:
        raise HTTPException(500, detail="启动设置未能保存。") from exc
    return await _report(repo)
