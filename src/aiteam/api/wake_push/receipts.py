"""On-demand Codex wake receipts. Only a matching prompt confirms intake."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from aiteam.api import codex_turn, codex_views
from aiteam.api.session_presence import CODEX_SILENCE_SECONDS, Presence
from aiteam.api.wake_push.orca import QueueFallback
from aiteam.api.wake_push.specs import delivery_sources
from aiteam.api.wake_push.status import UNKNOWN_AFTER_MINUTES
from aiteam.clock import ensure_utc
from aiteam.storage.wake_push import CODEX_SKIP_REQUESTED, CODEX_WITHDRAWN, WakePushStore
from aiteam.types import WakeDelivery, WakeReason, WakeStage

_QUEUE_ROUTES = {
    "queue_only": "既有独立窗口只能排队。中断后无法自动恢复，长回合中无法从队列插入。",
    "queue": "OS 共享窗口空闲时已入队，等待提示钩子确认。",
    "resume": "恢复从最早的队首开始。本条唤醒仍待提示钩子确认。",
}
_ORCA_ROUTES = {"orca_input", "orca_submit"}
_FALLBACK_REASONS = {
    QueueFallback.WINDOW: "无法核实同一本机 Codex 窗口或它正在等待交互",
    QueueFallback.IDLE: "窗口空闲，沿用原生队列",
    QueueFallback.UNKNOWN: "目标回合状态未知",
    QueueFallback.CLI: "本机 Orca 命令不可用",
    QueueFallback.PROMPT: "不能确认输入框为空且无遮挡",
    QueueFallback.DRAFT: "输入框内有草稿",
    QueueFallback.REFUSED: "Orca 明确拒绝写入",
    QueueFallback.TIMEOUT: "核实窗口超时",
}
_WAITING_STATES = frozenset({"submitting", "queued", "accepted", "overdue"})
_TURN_LOOKUP_SECONDS = 0.15


def _progress(row: WakeDelivery, age: int) -> tuple[str, str, str]:
    if row.stage == WakeStage.SKIPPED:
        if row.reason == WakeReason.CODEX_HOME_CONFLICT and row.detail:
            return "skipped", row.reason, f"请核对两个 Codex 目录。{row.detail}"
        return "skipped", row.reason, "检查花名册中的收件人、当前线程和配置目录。"
    if row.stage == WakeStage.FAILED:
        return "failed", row.reason, "核对传输失败原因和目标窗口，确认未送达后再决定是否重发。"
    if row.stage == WakeStage.DELIVERED and row.codex_wake_id and row.turn_at:
        return "turn_started", "", ""
    if row.channel_acknowledged:
        return "channel_acknowledged", "read_watermark_reached", ""
    if row.stage == WakeStage.ATTEMPTED:
        if row.reason == WakeReason.CODEX_WRITE_UNCERTAIN:
            return "unknown", row.reason, "提交结果待核实。请先复查该条回执，避免重复发送。"
        if age >= UNKNOWN_AFTER_MINUTES * 60:
            action = "提交" if row.codex_route else "入队"
            return "unknown", "transport_unconfirmed", f"没有收到{action}结果，请先核对目标线程，避免重复发送。"
        return "submitting", "transport_pending", ""
    accepted = row.codex_route == "steer" or row.codex_route in _ORCA_ROUTES
    if row.stage != WakeStage.WRITTEN or not row.codex_wake_id or not (
        row.body_sent or row.codex_route in _QUEUE_ROUTES or accepted
    ):
        return "unknown", "no_correlated_receipt", "旧记录没有逐条回执，请核对接收方的实际处理结果。"
    if age >= CODEX_SILENCE_SECONDS:
        return ("overdue", "turn_unconfirmed",
                "尚未收到该条输入的回合确认。请核对窗口是否忙碌、上次是否中断及 Hook 状态，勿盲目重发。")
    if accepted:
        return "accepted", "awaiting_turn", ""
    if row.reason == WakeReason.CODEX_QUEUE_START_UNCERTAIN:
        return "queued", row.reason, "请先核对恢复结果，避免重复发送。"
    if row.codex_route == "queue_only" and row.target_idle is False:
        return "queued", row.reason or "awaiting_turn", ""
    return "queued", "awaiting_turn", ""


def _queued_at(row: WakeDelivery, state: str) -> datetime | None:
    if row.codex_route:
        if row.codex_route in _QUEUE_ROUTES and row.stage in {
            WakeStage.WRITTEN, WakeStage.DELIVERED, WakeStage.READ_CONFIRMED,
        }:
            return row.transport_at if not row.merged_into else None
        return None
    if state in {"queued", "overdue", "turn_started"} or (
        state == "channel_acknowledged" and row.stage == WakeStage.WRITTEN and row.body_sent
    ):
        return row.transport_at
    return None


def _route_details(row: WakeDelivery, state: str, age: int) -> dict:
    result: dict = {"codex_route": row.codex_route}
    notices: list[str] = []
    if row.merged_into:
        result.update(merged_into=row.merged_into,
                      merged_wake_lookup={"message_id": row.merged_into, "project_id": row.project_id})
        notices.append("已合并到首条唤醒。" if row.stage == WakeStage.READ_CONFIRMED else "已合并到第 1 条待处理的唤醒")
    if row.codex_route in _ORCA_ROUTES:
        if row.stage == WakeStage.ATTEMPTED:
            notices.append("已尝试送入，未确认进入回合。请核对窗口，避免重复发送。")
        elif state == "turn_started":
            notices.append("已直送到窗口。")
        elif row.stage == WakeStage.WRITTEN:
            notices.append("已直送到窗口，未确认进入回合。指针可能还在输入框中，请勿重复发送。")
    if row.codex_route == "queue_only" and row.stage in {WakeStage.WRITTEN, WakeStage.DELIVERED}:
        if fallback := _FALLBACK_REASONS.get(row.detail):
            notices.append(f"已退回排队，原因是{fallback}。")
    if state == "turn_started":
        notices.append("根会话提示钩子已确认这次唤醒。模型采样和信道正文的已读状态需分别确认。")
    elif row.stage == WakeStage.READ_CONFIRMED and row.detail == CODEX_WITHDRAWN:
        notices.append("本组点名已全部确认，已撤回队列中的唤醒。")
    elif row.stage == WakeStage.READ_CONFIRMED and row.detail == CODEX_SKIP_REQUESTED:
        notices.append("本组点名已全部确认，已请求钩子跳过这次唤醒。")
    elif row.stage == WakeStage.WRITTEN and not row.merged_into and row.codex_route == "steer":
        notices.append("已追加到当前回合。若该回合正在可由输入打断的睡眠，输入可使睡眠提前结束。尚无提示钩子确认。")
    elif row.codex_hint_pending is False and state in {"submitting", "queued", "overdue", "unknown"}:
        notices.append("工具完成响应已附未读指引，唤醒输入仍未确认进入回合。")
    elif row.stage == WakeStage.WRITTEN and not row.merged_into and row.detail not in _FALLBACK_REASONS:
        if row.reason == WakeReason.CODEX_QUEUE_START_UNCERTAIN:
            notices.append("已入队，恢复回合的结果待核实。恢复时会从最早的队首开始。")
        elif row.codex_route == "queue_only" and row.target_idle is False:
            notices.append("已入队，共享窗口尚未确认恢复。请核对窗口和队首状态。")
        elif row.codex_route == "queue_only" and row.codex_hint_pending:
            notices.append("独立 Orca 窗口已排队，中断后无法自动恢复。工具完成时可附带未读指引。")
        elif row.codex_route == "queue" and row.target_idle is False:
            notices.append("已入共享窗口队列，等待原生队列处理和提示钩子确认。")
        elif row.codex_route in _QUEUE_ROUTES:
            notices.append(_QUEUE_ROUTES[row.codex_route])
    if state in _WAITING_STATES:
        subject = "首条唤醒" if row.merged_into and row.transport_at else "本条"
        notices.append(f"{subject}已等待 {age} 秒。")
    if notices:
        result["notice"] = " ".join(notices)
    return result


def receipt(row: WakeDelivery, now: datetime, *, presence: Presence | None = None) -> dict:
    """Project the transport and the matching prompt hook's evidence for the sender."""
    since = row.transport_at or row.reserved_at or row.decided_at
    end = row.turn_at if row.stage == WakeStage.DELIVERED and row.codex_wake_id and row.turn_at else now
    age = max(0, int((ensure_utc(end) - ensure_utc(since)).total_seconds()))
    state, reason, next_step = _progress(row, age)
    result = {
        "message_id": row.message_id, "thread_id": row.target_session_id, "channel": row.channel,
        "mention": row.mention, "queue_item_id": row.queue_item_id if not row.merged_into else None,
        "age_seconds": age,
        "queued_at": _queued_at(row, state),
        "turn_at": row.turn_at if state == "turn_started" else None,
        "state": state, "reason": reason,
    }
    if row.codex_route:
        result.update(_route_details(row, state, age))
    if state == "overdue" and presence is not None:
        live = presence.possible_codex_threads()
        if (live is not None and row.target_session_id not in live
                and row.target_window_id not in presence.open_window_ids):
            closed = "窗口已关，未确认送达。消息已存，对方回来后能读到"
            result.update(state="window_closed", reason="window_closed",
                          notice=f"{result['notice']} {closed}" if "notice" in result else closed)
            return result
    if next_step:
        result["next_step"] = next_step
    return result


async def _observed_turn(row: WakeDelivery, presence: Presence) -> codex_turn.Turn | None:
    view = codex_views.selected(presence.windows, row.target_session_id)
    if view is None or codex_views.public_id(view) != row.target_window_id:
        return None
    writer, = presence.windows.targets[row.target_session_id]
    try:
        async with asyncio.timeout(_TURN_LOOKUP_SECONDS):
            return await asyncio.to_thread(codex_turn.observe, writer)
    except TimeoutError:
        return None


def _describe_turn(item: dict, turn: codex_turn.Turn | None) -> None:
    notices = [item["notice"]] if "notice" in item else []
    if turn is None:
        notices.append("目标回合状态未知。")
    else:
        summary: dict[str, str | int] = {
            "id": turn.id, "state": turn.state, "observed_at": turn.observed_at.isoformat(),
        }
        item["target_turn"] = summary
        descriptions = {"running": "查询时目标回合仍在运行。", "idle": "最近观察到目标回合已完成。",
                        "interrupted": "最近观察到目标回合已中断。"}
        notices.append(descriptions[turn.state])
        if turn.started_at is not None:
            summary["started_at"] = turn.started_at.isoformat()
            if turn.state == "running":
                elapsed = int((turn.observed_at - turn.started_at).total_seconds())
                summary["elapsed_seconds"] = elapsed
                notices.append(f"回合已运行 {elapsed} 秒。")
        if turn.sleep_requested_ms is not None:
            summary["sleep_requested_ms"] = turn.sleep_requested_ms
            seconds = f"{turn.sleep_requested_ms / 1_000:.3f}".rstrip("0").rstrip(".")
            notices.append(f"睡眠请求时长 {seconds} 秒，开始和结束时间未知。")
    if item.get("codex_route") == "queue_only":
        notices.append("对方能处理原生队列时才可能看到这条输入。")
    notices.append("预计可见时间未知。")
    item["notice"] = " ".join(notices)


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
    items = [receipt(row, now, presence=presence) for row in rows]
    if (message_id and presence is not None and len(rows) == 1 and not rows[0].merged_into
            and items[0]["state"] in _WAITING_STATES):
        _describe_turn(items[0], await _observed_turn(rows[0], presence))
    return {"total": total, "threshold_seconds": CODEX_SILENCE_SECONDS, "offset": offset,
            "truncated": offset + len(rows) < total,
            "items": items}


async def sender_summary(store: WakePushStore, project_id: str, caller_session_id: str, now: datetime, *,
                         presence: Presence) -> dict | None:
    """Scope a sender by the host session header, independently of display names."""
    if not caller_session_id:
        return None
    page = await inventory(store, project_id, now, limit=1, presence=presence, sender_session_id=caller_session_id)
    if not page["items"]:
        return None
    return {"count": page["total"], "oldest_seconds": page["items"][0]["age_seconds"]}
