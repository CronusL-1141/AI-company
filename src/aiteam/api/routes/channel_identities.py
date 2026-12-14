"""Channel identities: the roster of a project's sessions and the declaration check.

Local face: the identity table holds this machine's sessions, and presence is
judged from this machine's processes. Registered before the channel routes so no
``{channel}`` pattern can take these paths.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from aiteam.api import channel_identity_reads
from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.api.channel_identity import PROBLEM_TEXT, resolve_task
from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIResponse
from aiteam.api.wake_push import receipts
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import RouteSurface

router = APIRouter(prefix="/api/channels", tags=["channels"])
# Sync face of these routes (aiteam.sync.surface): this machine's sessions and processes.
ROUTE_SURFACE = RouteSurface.local()

ROSTER_DEFAULT = 50
ROSTER_MAX = 200


def _project(project_id: str) -> str:
    if not project_id.strip():
        raise HTTPException(status_code=400, detail="project_id is required")
    return project_id


@router.get("/identities", response_model=APIResponse[dict])
async def list_channel_identities(
    request: Request,
    project_id: str = Query(max_length=64, description="Project id"),
    task_id: str | None = Query(default=None, max_length=64, description="Only show sessions handling this task"),
    limit: int = Query(default=ROSTER_DEFAULT, ge=1, le=ROSTER_MAX),
    message_id: str = Query(default="", max_length=64),
    session_id: str = Query(default="", max_length=256),
    wake_offset: int = Query(default=0, ge=0, le=2_147_483_647),
    include_history: bool = Query(default=False),
    include_unknown_windows: bool = Query(default=False),
    include_wakes: bool = Query(default=False),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """Present identities, with counts and optional details for other sessions and wakes."""
    project_id = _project(project_id)
    if task_id is not None:
        task = await resolve_task(repo, project_id, task_id)
        if isinstance(task, str):
            raise HTTPException(status_code=400, detail={"problem": task, "message": PROBLEM_TEXT[task][0]})
        task_id = task.id
    caller = request.headers.get(SESSION_HEADER, "")
    data, presence = await channel_identity_reads.roster(
        repo, project_id, limit=limit, caller_session_id=caller,
        include_history=include_history, include_unknown_windows=include_unknown_windows, task_id=task_id,
    )
    if include_wakes or message_id or session_id:
        data["codex_wakes"] = await receipts.inventory(
            WakePushStore(repo.db_url), project_id, presence.now, limit=limit,
            message_id=message_id, session_id=session_id, offset=wake_offset, presence=presence,
        )
    elif caller:
        summary = await receipts.sender_summary(
            WakePushStore(repo.db_url), project_id, caller, presence.now, presence=presence,
        )
        if summary is not None:
            data["my_pending_wakes"] = summary
    return APIResponse(data=data)


@router.get("/identity/check", response_model=APIResponse[dict])
async def check_channel_identity(
    request: Request,
    project_id: str = Query(default="", max_length=64,
                            description="Project id; empty: the calling session's own"),
    name: str | None = Query(default=None, max_length=200, description="Name to declare; empty clears"),
    task_id: str | None = Query(default=None, max_length=64, description="Legacy: add one task; empty clears all"),
    add_tasks: list[str] | None = Query(default=None, description="Task IDs or prefixes to add"),
    drop_tasks: list[str] | None = Query(default=None, description="Task IDs or prefixes to drop"),
    explicit_project: bool = Query(default=False, description="The caller named project_id itself"),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """Whether a declaration can take effect as written ("invalid" / "pending"), and who holds the name now.

    Writes nothing.
    """
    data = await channel_identity_reads.check_declaration(
        repo, project_id.strip(), name=name, task_id=task_id, add_tasks=add_tasks, drop_tasks=drop_tasks,
        caller_session_id=request.headers.get(SESSION_HEADER, ""), explicit_project=explicit_project,
    )
    return APIResponse(data=data)
