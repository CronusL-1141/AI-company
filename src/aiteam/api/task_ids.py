"""Resolve short row IDs at the API boundary: tasks within a confirmed project, reports in all."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, HTTPException

from aiteam.api.deps import get_scoped_repository
from aiteam.storage.repository import (
    ID_PREFIX_CANDIDATES_SHOWN,
    StorageRepository,
    is_full_uuid,
    is_uuid_prefix,
)


async def resolve_id_reference(
    value: str,
    find_candidates: Callable[[str], Awaitable[list[dict[str, str]]]],
    *,
    kind: str,
    malformed: str,
    not_found: str,
) -> str:
    """A full UUID as given; a prefix to the one row ``find_candidates`` returns for it.

    400 ``malformed`` unless ``value`` is a UUID or a prefix of one, 404 ``not_found``
    when no row starts with it, 409 listing the candidates when several do. The finders
    fetch one row past ID_PREFIX_CANDIDATES_SHOWN, so the listing says when it was cut.
    """
    if is_full_uuid(value):
        return value
    if not is_uuid_prefix(value):
        raise HTTPException(status_code=400, detail=malformed)
    candidates = await find_candidates(value)
    if not candidates:
        raise HTTPException(status_code=404, detail=not_found)
    if len(candidates) > 1:
        raise HTTPException(status_code=409, detail={
            "error": f"ambiguous_{kind}_prefix", "prefix": value,
            "candidates": candidates[:ID_PREFIX_CANDIDATES_SHOWN],
            "truncated": len(candidates) > ID_PREFIX_CANDIDATES_SHOWN,
        })
    return candidates[0]["id"]


async def resolve_task_reference(task_id: str, repo: StorageRepository) -> str:
    """Full UUIDs retain exact lookup semantics; prefixes require a known project."""

    async def in_project(prefix: str) -> list[dict[str, str]]:
        if not repo._project_scope or await repo.get_project(repo._project_scope) is None:
            raise HTTPException(status_code=400, detail="任务短 ID 需要明确且已注册的项目上下文")
        return await repo.find_task_prefix_candidates(prefix)

    return await resolve_id_reference(
        task_id, in_project, kind="task",
        malformed="任务 ID 前缀须为至少 8 位的 UUID 前缀", not_found=f"当前项目中不存在任务 {task_id}",
    )


async def resolve_task_id(
    task_id: str,
    repo: StorageRepository = Depends(get_scoped_repository),
) -> str:
    return await resolve_task_reference(task_id, repo)


TaskId = Annotated[str, Depends(resolve_task_id)]
