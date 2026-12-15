"""AI Team OS — user notice routes (docs/user-notice-design.md §5.5).

Exit hooks call ``POST /api/notices/pending`` and print what comes back; the
Dashboard, ``/os-doctor`` and the notice tools read ``GET /api/notices``.
All handlers are async and keep file IO in worker threads.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from aiteam.api import cc_config_scope, launch_arrivals
from aiteam.api.deps import get_hook_translator, get_repository
from aiteam.api.language import resolve_language
from aiteam.api.wake_push.observer import TURN_EVENT, observe_turn, skip_acknowledged_input
from aiteam.clock import utc_now
from aiteam.services.notices import ledger
from aiteam.services.notices.catalog import CATALOG, DESIGN_NUMBER, KIND_RANK, SEVERITY_RANK, render_entry
from aiteam.services.notices.detectors import registration
from aiteam.services.notices.detectors.decisions import expire_stale, in_scope, is_real_pending
from aiteam.services.notices.detectors.registration import dismiss_dir
from aiteam.services.notices.waiting import BRIEFING_AGGREGATES, OPEN_STATUSES, WAITING_IDS, list_waiting
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import CodexHint
from aiteam.surrogates import replace_lone_surrogates
from aiteam.types import (
    LeaderBriefing,
    Notice,
    NoticeDelivery,
    NoticeKind,
    NoticeStatus,
    PendingRequest,
    PendingResponse,
    RouteSurface,
)

router = APIRouter(prefix="/api/notices", tags=["notices"])
# Sync face of these routes (aiteam.sync.surface): Notices describe this machine's installation; they never travel.
ROUTE_SURFACE = RouteSurface.local()

_STATUS_FILTERS = {
    "active": OPEN_STATUSES,
    "all": None,
    "cleared": (NoticeStatus.CLEARED.value,),
    "dismissed": (NoticeStatus.DISMISSED.value,),
    "snoozed": (NoticeStatus.SNOOZED.value,),
    "expired": (NoticeStatus.EXPIRED.value,),
}
_ACTION = re.compile(r"「[^」]+」|\"[^\"]+\"")
_MAX_CONSENT_BYTES = 64 * 1024


def _catalog_filter(kinds: list[str] | None, group: str) -> list[str] | None:
    """Catalog ids matching the kind list and group ("immediate" / "queued"), None for all."""
    if not kinds and not group:
        return None
    chosen = []
    for entry in CATALOG.values():
        if not entry.ledger:
            continue
        if kinds and entry.kind.value not in kinds:
            continue
        immediate = "immediate" in entry.render_at
        if (group == "immediate" and not immediate) or (group == "queued" and immediate):
            continue
        chosen.append(entry.id)
    return chosen


class NoticeRegisterBody(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    catalog_id: str = Field(min_length=1, max_length=64)
    variant: str = Field(default="", max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    project_id: str = Field(default="", max_length=64)
    session_id: str = Field(default="", max_length=256)
    host: Literal["", "cc", "codex"] = ""
    source: str = Field(default="", max_length=100)


def _delivery_summary(delivery: NoticeDelivery | None) -> dict | None:
    if delivery is None:
        return None
    return delivery.model_dump(mode="json", exclude={"id", "key"})


def _summary(notice: Notice, language: str, host: str, last: NoticeDelivery | None) -> dict:
    entry = CATALOG.get(notice.catalog_id)
    host = notice.host or host
    line = ""
    action = ""
    if entry is not None:
        line = render_entry(
            entry, variant=notice.variant, language=language, host=host, params=notice.params,
        ).plain
        match = _ACTION.search(line)
        action = match.group(0) if match else ""
    return {
        "key": notice.key,
        "catalog_id": notice.catalog_id,
        "design_number": DESIGN_NUMBER.get(notice.catalog_id, ""),
        "kind": entry.kind.value if entry else "",
        "color": entry.color.value if entry else "",
        "severity": entry.severity.value if entry else "",
        "status": notice.status.value,
        "variant": notice.variant,
        "user_line": line,
        "action": action,
        "project_id": notice.project_id,
        "folder": registration.scope_folder(notice.project_id),
        "session_id": notice.session_id,
        "host": notice.host,
        "source": notice.source,
        "first_seen_at": notice.first_seen_at.isoformat(),
        "last_seen_at": notice.last_seen_at.isoformat(),
        "cleared_at": notice.cleared_at.isoformat() if notice.cleared_at else None,
        "snoozed_until": notice.snoozed_until.isoformat() if notice.snoozed_until else None,
        "last_delivery": _delivery_summary(last),
    }


async def _language(language: str | None) -> str:
    if language in ("zh", "en"):
        return language
    return (await resolve_language(host="system"))["effective"]


def _codex_intake_note(language: str, hint: CodexHint) -> str:
    channel, wake_id, count, reader, project_id = hint
    read = f"channel_read(channel={json.dumps(channel)}, wake_id={json.dumps(wake_id)}, limit=200)"
    name = json.dumps(reader) if reader else "<current_session_name>"
    ack = (f"channel_read_ack(channel=<channel>, reader={name}, project_id={json.dumps(project_id)}, "
           "last_read_at=<created_at>)")
    if language == "zh":
        summary = f"本次唤醒有 {count} 条未读点名。"
        if count == 0:
            return summary
        return (
            f"{summary} 用 {read} 读取。若返回条数累计少于 total，保留起始频道和 wake_id，"
            "把累计条数传给 wake_offset 继续读取。"
            f"翻完后每个实际返回的频道只调用一次 {ack}。"
            "确认前补读本项目、本频道更早或同一时刻的未读，时间填本频道实读最后一条的 created_at。"
        )
    noun = "mention" if count == 1 else "mentions"
    summary = f"This wake has {count} unread {noun}."
    if count == 0:
        return summary
    return (
        f"{summary} Read with {read}. If the running row count is less than total, keep the starting channel "
        "and wake_id and pass that count as wake_offset to continue. "
        f"After reading all pages, call {ack} once per returned channel. Read earlier or tied unread messages "
        "in this project and channel first. Use the created_at of the last message actually read in that channel."
    )


@router.post("/pending", response_model=PendingResponse)
async def pending_notices(
    body: PendingRequest,
    repo: StorageRepository = Depends(get_repository),
) -> PendingResponse:
    """Everything one hook exit should show now: rendered lines and model notes.

    Imports the hook's local records, marks reported deliveries as written, runs
    the detectors for this moment, confirms or refires unreliable deliveries,
    then claims at most the budgeted number of notices atomically. The detectors
    look at the config folder the session reports in its facts (cc_config_scope).
    """
    folder = await cc_config_scope.session_folder(
        body.session_id, cc_config_scope.accept(body.facts.config_dir),
        cc_config_scope.folder_of_transcript(body.transcript_path),
    )
    if (body.host == "codex" and body.codex_launch and body.event in launch_arrivals.EVENTS
            and launch_arrivals.might_be_pending(repo)):
        get_hook_translator().schedule_codex_launch_prompt(
            session_id=body.session_id, cwd=body.cwd, metadata=body.codex_launch, at=utc_now(),
        )
    # The first prompt can also be carrying an outstanding SessionStart notice.
    wake_id = body.codex_wake_id if body.host == "codex" and body.event in {TURN_EVENT, "SessionStart"} else ""
    project_id = ""
    if wake_id:
        project_id, _ = await registration.resolve_project_id(repo, body.cwd)
        if project_id and body.project_id and body.project_id != project_id:
            wake_id = ""
        project_id = project_id or body.project_id
        if wake_id and body.codex_wake_proof and await skip_acknowledged_input(
            repo, project_id, body.session_id, wake_id, body.codex_wake_proof,
        ):
            return PendingResponse(project_id=project_id, codex_skip_wake_id=wake_id)
    intake = None
    if body.event == TURN_EVENT or wake_id:
        intake = await observe_turn(
            repo, body.host, body.session_id, utc_now(), codex_wake_id=wake_id, codex_project_id=project_id,
        )
    with cc_config_scope.bound(folder):
        response = await ledger.pending(repo, body)
    if intake is not None:
        note = _codex_intake_note(response.language, intake)
        response.model_text = "\n\n".join(filter(None, (response.model_text, note)))
    return response


@router.get("")
async def list_notices(
    status: Literal["active", "all", "cleared", "dismissed", "snoozed", "expired", "waiting"] = "active",
    host: Literal["cc", "codex"] = "cc",
    project_id: str | None = Query(default=None, max_length=64),
    language: str | None = Query(default=None, max_length=8),
    fresh: int = Query(default=0, ge=0, le=1),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    kind: str = Query(default="", max_length=64,
                      description="Comma-separated kinds: status, action, decision, blocked, done"),
    group: Literal["", "immediate", "queued"] = "",
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Paged notice summaries; ``fresh=1`` runs every detector first.

    ``status=waiting`` lists what waits on the user, the notices ``/summary``
    counts (``services.notices.waiting``). ``group=immediate`` keeps the lines
    shown on the spot (blocks, branch switches), ``queued`` the rest; ``kind``
    and ``group`` only narrow ``waiting``.
    """
    kinds = [item.strip() for item in kind.split(",") if item.strip()]
    unknown = sorted(set(kinds) - {member.value for member in NoticeKind})
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown kind: {', '.join(unknown)}")
    now = utc_now()
    if fresh:
        await ledger.refresh(repo, host=host, now=now)
    else:
        await ledger.expire_ttl(repo, now)
    await registration.sweep(repo, now)
    chosen = await _language(language)
    catalog_ids = _catalog_filter(kinds, group)
    project_ids = None if project_id is None else [project_id]
    if status == "waiting":
        rows, total = await list_waiting(
            repo, now, catalog_ids=catalog_ids, project_ids=project_ids, limit=limit, offset=offset,
        )
    else:
        rows, total = await repo.list_notices(
            statuses=_STATUS_FILTERS[status], catalog_ids=catalog_ids, project_ids=project_ids,
            limit=limit, offset=offset,
        )
    latest: dict[str, NoticeDelivery] = {}
    if rows:
        for delivery in await repo.list_notice_deliveries(keys=[row.key for row in rows]):
            latest.setdefault(delivery.key, delivery)
    return {
        "items": [_summary(row, chosen, host, latest.get(row.key)) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "language": chosen,
    }


def _banner_rank(notice: Notice) -> tuple:
    entry = CATALOG[notice.catalog_id]
    return -SEVERITY_RANK[entry.severity], KIND_RANK[entry.kind], -notice.last_seen_at.timestamp()


async def _banner(
    repo: StorageRepository, rows: list[Notice], briefings: list[LeaderBriefing], language: str,
) -> tuple[dict | None, int]:
    """The most severe, newest waiting notice and how many waiting items it represents."""
    for notice in sorted(rows, key=_banner_rank):
        represented = 1
        if notice.catalog_id in BRIEFING_AGGREGATES:
            # E08 belongs to one project (plus unbound briefings), whereas the
            # Dashboard total spans all projects. Count live rows, never the
            # rendered string or a detector's potentially stale snapshot n.
            represented_briefings = [item for item in briefings if in_scope(item, notice.project_id)]
            represented = len(represented_briefings)
            if not represented:
                continue
            notice = notice.model_copy(update={
                "params": {**notice.params, "n": represented, "title": represented_briefings[0].title},
            })
        last = await repo.list_notice_deliveries(keys=[notice.key])
        return _summary(notice, language, "cc", last[0] if last else None), represented
    return None, 0


@router.get("/summary")
async def notice_summary(
    language: str | None = Query(default=None, max_length=8),
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """What waits on the user, for the banner, the sidebar badge and the overview card.

    ``total`` = waiting notices (``notices``: the rows ``GET
    /api/notices?status=waiting`` lists) + real pending briefings + unfinished
    tasks whose structured ``waiting_on.kind`` is ``user`` (the task-wall
    waiting list predicate). ``top`` is the most severe, newest waiting notice
    (the pending-decisions aggregate included), or null. ``top_count`` is how
    many of those items the banner represents; ``others`` excludes those items
    (E08 can represent several briefings). The historical ``total`` remains the
    complete waiting count.
    """
    now = utc_now()
    await ledger.expire_ttl(repo, now)
    await registration.sweep(repo, now)
    rows, _ = await list_waiting(repo, now, with_briefing_aggregate=True)
    notices = sum(1 for row in rows if row.catalog_id in WAITING_IDS)
    await expire_stale(repo, now)
    briefings = [item for item in await repo.list_briefings(status="pending") if is_real_pending(item)]
    tasks = await repo.count_waiting_user_tasks()
    chosen = await _language(language)
    total = notices + len(briefings) + tasks
    top, top_count = await _banner(repo, rows, briefings, chosen)
    return {
        "notices": notices,
        "briefings": len(briefings),
        "tasks": tasks,
        "total": total,
        "top_count": top_count,
        "others": total - top_count,
        "top": top,
        "language": chosen,
    }


@router.post("/consent")
async def record_consent(
    body: dict[str, Any],
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Record one conversation-authorised config write (a ``consent`` record).

    Same record shape and import as the hooks' local record file, so a write
    reported here and later again from that file lands once.
    """
    # Sent by a hook script as well as by the MCP tool: replaced, not refused
    # (see aiteam.types.SurrogateTolerantBody; this body has no model to carry it).
    body = replace_lone_surrogates(body)
    if body.get("kind") != "consent":
        raise HTTPException(status_code=400, detail="kind must be consent")
    record_id = body.get("uuid")
    if not isinstance(record_id, str) or not 8 <= len(record_id) <= 64:
        raise HTTPException(status_code=400, detail="uuid must be 8-64 characters")
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > _MAX_CONSENT_BYTES:
        raise HTTPException(status_code=413, detail="consent record too large")
    host = body.get("host") if body.get("host") in ("cc", "codex") else "cc"
    await ledger.import_local_records(repo, host, [body], utc_now())
    return {"success": True, "uuid": record_id}


@router.post("", response_model=Notice)
async def register_notice(
    body: NoticeRegisterBody,
    repo: StorageRepository = Depends(get_repository),
) -> Notice:
    """Register or refresh one notice by key (catalog-validated)."""
    try:
        return await ledger.register(
            repo, key=body.key, catalog_id=body.catalog_id, variant=body.variant,
            params=body.params, project_id=body.project_id, session_id=body.session_id,
            host=body.host, source=body.source,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _existing(repo: StorageRepository, key: str) -> Notice:
    notice = await repo.get_notice(key)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return notice


@router.post("/{key:path}/dismiss", response_model=Notice)
async def dismiss_notice(key: str, repo: StorageRepository = Depends(get_repository)) -> Notice:
    """Dismiss for good. For an unregistered folder this is the "skip" answer."""
    notice = await _existing(repo, key)
    if notice.catalog_id == "unregistered_dir":
        await dismiss_dir(key.split(":", 1)[1])
    return await repo.set_notice_status(key, NoticeStatus.DISMISSED, utc_now())  # type: ignore[return-value]


@router.post("/{key:path}/snooze", response_model=Notice)
async def snooze_notice(
    key: str,
    hours: float = Query(gt=0, le=24 * 365),
    repo: StorageRepository = Depends(get_repository),
) -> Notice:
    """Hide until ``hours`` from now; it becomes active again afterwards."""
    await _existing(repo, key)
    now = utc_now()
    return await repo.set_notice_status(  # type: ignore[return-value]
        key, NoticeStatus.SNOOZED, now, snoozed_until=now + timedelta(hours=hours),
    )


@router.post("/{key:path}/clear", response_model=Notice)
async def clear_notice(key: str, repo: StorageRepository = Depends(get_repository)) -> Notice:
    """Mark resolved; a detector hit later revives it."""
    await _existing(repo, key)
    return await repo.set_notice_status(key, NoticeStatus.CLEARED, utc_now())  # type: ignore[return-value]


@router.get("/{key:path}")
async def get_notice(
    key: str,
    host: Literal["cc", "codex"] = "cc",
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Full detail: parameters, model notes in both languages, every delivery."""
    notice = await _existing(repo, key)
    entry = CATALOG.get(notice.catalog_id)
    host = notice.host or host
    rendered = {}
    if entry is not None:
        for language in ("zh", "en"):
            result = render_entry(entry, variant=notice.variant, language=language, host=host, params=notice.params)
            rendered[language] = {"user_line": result.plain, "model_note": result.model}
    deliveries = await repo.list_notice_deliveries(keys=[key])
    return {
        "notice": notice.model_dump(mode="json"),
        "folder": registration.scope_folder(notice.project_id),
        "design_number": DESIGN_NUMBER.get(notice.catalog_id, ""),
        "kind": entry.kind.value if entry else "",
        "color": entry.color.value if entry else "",
        "severity": entry.severity.value if entry else "",
        "rendered": rendered,
        "deliveries": [delivery.model_dump(mode="json") for delivery in deliveries],
    }
