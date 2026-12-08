"""Channel identities: the roster of a project's sessions and the declaration check.

Local face: the identity table holds this machine's sessions, and presence is
judged from this machine's processes. Registered before the channel routes so no
``{channel}`` pattern can take these paths.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from aiteam.api import channel_identity_reads
from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIResponse
from aiteam.storage.repository import StorageRepository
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
    limit: int = Query(default=ROSTER_DEFAULT, ge=1, le=ROSTER_MAX),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """Sessions of the project with a channel identity, present ones first.

    A Claude Code caller's own row is marked (``is_you``) from its session header;
    a Codex caller's request does not say which thread it is.
    """
    data = await channel_identity_reads.roster(
        repo, _project(project_id), limit=limit, caller_session_id=request.headers.get(SESSION_HEADER, ""),
    )
    return APIResponse(data=data)


@router.get("/identity/check", response_model=APIResponse[dict])
async def check_channel_identity(
    request: Request,
    project_id: str = Query(default="", max_length=64,
                            description="Project id; empty: the calling session's own"),
    name: str | None = Query(default=None, max_length=200, description="Name to declare; empty clears"),
    task_id: str | None = Query(default=None, max_length=64, description="Task to declare; empty clears"),
    explicit_project: bool = Query(default=False, description="The caller named project_id itself"),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """Whether a declaration can take effect as written ("invalid" / "pending"), and who holds the name now.

    Writes nothing.
    """
    data = await channel_identity_reads.check_declaration(
        repo, project_id.strip(), name=name, task=task_id,
        caller_session_id=request.headers.get(SESSION_HEADER, ""), explicit_project=explicit_project,
    )
    return APIResponse(data=data)
