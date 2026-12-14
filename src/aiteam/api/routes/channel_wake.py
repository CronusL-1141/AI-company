"""Wake push diagnostics: the ledger rows, for finding out why a mention woke nobody.

Read only, summary fields only (never a message's text). Someone reports "it did not
arrive": look the message up by id, or the target session by id, and the row's stage
and reason say what happened (``no_holder``, ``ambiguous``, ``awaiting_read``, ``failed``
with ``timeout``...). A stage is shown as read: a write or an attempt left without
news reads ``unknown`` (aiteam.api.wake_push.status).

Local face: the ledger is this machine's pushes to this machine's sessions.
Registered before the channel routes so no ``{channel}`` pattern can take the path.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from aiteam.api import session_presence
from aiteam.api.deps import get_repository
from aiteam.api.schemas import APIResponse
from aiteam.api.wake_push.receipts import receipt
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.api.wake_push.status import stage_as_read
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, RouteSurface, WakeDelivery

router = APIRouter(prefix="/api/channels", tags=["channels"])
# Sync face of these routes (aiteam.sync.surface): this machine's pushes to its own sessions.
ROUTE_SURFACE = RouteSurface.local()

DELIVERIES_DEFAULT = 50
DELIVERIES_MAX = 200


def _summary(row: WakeDelivery, now, presence: session_presence.Presence | None = None) -> dict:
    return {
        "message_id": row.message_id,
        "message_source": row.message_table,
        "project_id": row.project_id,
        "channel": row.channel,
        "mention": row.mention,
        "kind": row.kind,
        "sender": row.sender,
        "target_harness": row.target_harness,
        "target_session_id": row.target_session_id,
        "level": row.level,
        "stage": stage_as_read(row, now),
        "reason": row.reason,
        "decided_at": row.decided_at,
        "reserved_at": row.reserved_at,
        "transport_at": row.transport_at,
        "turn_at": row.turn_at,
        "read_at": row.read_at,
        "detail": row.detail,
        **({"codex_wake": receipt(row, now, presence=presence)}
           if row.target_harness == HarnessId.CODEX and row.message_source in delivery_sources() else {}),
    }


@router.get("/wake-deliveries", response_model=APIResponse[dict])
async def list_wake_deliveries(
    project_id: str = Query(default="", max_length=64, description="Only this project's rows"),
    message_id: str = Query(default="", max_length=64, description="Only the rows of this message"),
    session_id: str = Query(default="", max_length=256, description="Only the rows aimed at this session"),
    limit: int = Query(default=DELIVERIES_DEFAULT, ge=1, le=DELIVERIES_MAX),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """The newest wake push ledger rows that match, and how many match in all."""
    rows, total = await WakePushStore(repo.db_url).rows(
        project_id=project_id, message_id=message_id, session_id=session_id, limit=limit)
    now = utc_now()
    presence = None
    if message_id and any(row.target_harness == HarnessId.CODEX for row in rows):
        presence = await session_presence.project(ChannelIdentityStore(repo.db_url), rows[0].project_id, now=now)
    return APIResponse(data={"rows": [_summary(row, now, presence) for row in rows], "total": total})
