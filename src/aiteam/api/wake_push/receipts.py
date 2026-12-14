"""On-demand Codex wake receipts. Only a matching prompt confirms intake."""

from __future__ import annotations

from datetime import datetime, timedelta

from aiteam.api.session_presence import CODEX_SILENCE_SECONDS, Presence
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.api.wake_push.status import UNKNOWN_AFTER_MINUTES
from aiteam.clock import ensure_utc
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import WakeDelivery, WakeStage


def _progress(row: WakeDelivery, age: int) -> tuple[str, str, str]:
    if row.stage == WakeStage.SKIPPED:
        return "skipped", row.reason, "检查花名册中的收件人、当前线程和配置目录。"
    if row.stage == WakeStage.FAILED:
        return "failed", row.reason, "核对传输失败原因和目标窗口，确认未送达后再决定是否重发。"
    if row.stage == WakeStage.DELIVERED and row.codex_wake_id and row.turn_at:
        return "turn_started", "", ""
    if row.channel_acknowledged:
        return "channel_acknowledged", "read_watermark_reached", ""
    if row.stage == WakeStage.ATTEMPTED:
        if age >= UNKNOWN_AFTER_MINUTES * 60:
            return "unknown", "transport_unconfirmed", "没有收到入队结果，请先核对目标线程，避免重复发送。"
        return "submitting", "transport_pending", ""
    if row.stage != WakeStage.WRITTEN or not row.codex_wake_id or not row.body_sent:
        return "unknown", "no_correlated_receipt", "旧记录没有逐条回执，请核对接收方的实际处理结果。"
    if age >= CODEX_SILENCE_SECONDS:
        return ("overdue", "turn_unconfirmed",
                "尚未收到该条输入的回合确认。请核对窗口是否忙碌、上次是否中断及 Hook 状态，勿盲目重发。")
    return "queued", "awaiting_turn", ""


def receipt(row: WakeDelivery, now: datetime, *, presence: Presence | None = None) -> dict:
    """A historical turn or a channel read alone cannot confirm a specific queued message."""
    since = row.transport_at or row.reserved_at or row.decided_at
    end = row.turn_at if row.stage == WakeStage.DELIVERED and row.codex_wake_id and row.turn_at else now
    age = max(0, int((ensure_utc(end) - ensure_utc(since)).total_seconds()))
    state, reason, next_step = _progress(row, age)
    queued = state in {"queued", "overdue", "turn_started"} or (
        state == "channel_acknowledged" and row.stage == WakeStage.WRITTEN and row.body_sent
    )
    result = {
        "message_id": row.message_id, "thread_id": row.target_session_id, "channel": row.channel,
        "mention": row.mention, "queue_item_id": row.queue_item_id, "age_seconds": age,
        "queued_at": row.transport_at if queued else None,
        "turn_at": row.turn_at if state == "turn_started" else None,
        "state": state, "reason": reason,
    }
    if state == "overdue" and presence is not None:
        live = presence.possible_codex_threads()
        if (live is not None and row.target_session_id not in live
                and row.target_window_id not in presence.open_window_ids):
            result.update(state="window_closed", reason="window_closed",
                          notice="窗口已关，未确认送达；消息已存，对方回来后能读到")
            return result
    if next_step:
        result["next_step"] = next_step
    return result


async def inventory(store: WakePushStore, project_id: str, now: datetime, *, limit: int,
                    message_id: str = "", session_id: str = "", offset: int = 0,
                    presence: Presence | None = None, sender_session_id: str = "") -> dict:
    """Read the current backlog or the history of one message without modifying the ledger."""
    rows, total = await store.codex_wakes(
        project_id, delivery_sources(), message_id=message_id, session_id=session_id, limit=limit,
        offset=offset, sender_session_id=sender_session_id,
        overdue_at=now - timedelta(seconds=CODEX_SILENCE_SECONDS),
        live_threads=presence.possible_codex_threads() if presence else None,
        open_windows=presence.open_window_ids if presence else frozenset(),
    )
    return {"total": total, "threshold_seconds": CODEX_SILENCE_SECONDS, "offset": offset,
            "truncated": offset + len(rows) < total,
            "items": [receipt(row, now, presence=presence) for row in rows]}


async def sender_summary(store: WakePushStore, project_id: str, caller_session_id: str, now: datetime, *,
                         presence: Presence) -> dict | None:
    """Scope a sender by the host session header, independently of display names."""
    if not caller_session_id:
        return None
    page = await inventory(store, project_id, now, limit=1, presence=presence, sender_session_id=caller_session_id)
    if not page["items"]:
        return None
    return {"count": page["total"], "oldest_seconds": page["items"][0]["age_seconds"]}
