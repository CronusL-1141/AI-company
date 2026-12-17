"""AI Team OS — Event query routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from aiteam.api.deps import get_scoped_repository
from aiteam.api.schemas import APIListResponse
from aiteam.storage.repository import StorageRepository
from aiteam.types import Event, RouteSurface

router = APIRouter(prefix="/api/events", tags=["events"])
# Sync face of these routes (aiteam.sync.surface): The event log is written by the node the session runs on.
ROUTE_SURFACE = RouteSurface.session()


@router.get("", response_model=APIListResponse[Event])
async def list_events(
    type: str | None = Query(None, description="Event type filter"),
    type_prefix: str | None = Query(None, description="Literal event type prefix; type takes precedence"),
    each_type: list[str] = Query(
        [], max_length=20,
        description="The newest `limit` events of each of these types, one type after the other; "
                    "not combined with type and type_prefix",
    ),
    source: str | None = Query(None, description="Event source filter"),
    entity_id: str | None = Query(None, description="Filter by entity ID (task/agent/team/meeting)"),
    limit: int = Query(50, ge=1, le=200, description="Return count limit"),
    project_id: str = Query("", description="Filter events by project (including teamless tasks)"),
    origin: str | None = Query(None, max_length=64, description="Only events of this node; empty: not recorded"),
    repo: StorageRepository = Depends(get_scoped_repository),
) -> APIListResponse[Event]:
    """List system events, optionally filtered by type, source, entity_id, or project."""
    filters = {
        "source": source, "entity_id": entity_id, "limit": limit,
        "project_id": project_id or None, "origins": None if origin is None else (origin,),
    }
    if each_type:
        if type or type_prefix:
            raise HTTPException(status_code=422, detail="each_type cannot be combined with type or type_prefix")
        events = await repo.list_newest_of_each_type(each_type, **filters)
    else:
        events = await repo.list_events(event_type=type, type_prefix=type_prefix, **filters)
    return APIListResponse(data=events, total=len(events))
