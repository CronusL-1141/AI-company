"""AI Team OS — Channel messaging routes (v1.0 P1-6).

Provides cross-team channel communication with @mention semantics.
Channel formats: "team:<name>" / "project:<id>" / "global"
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.api.channel_recipients import check_send
from aiteam.api.deps import get_event_bus, get_repository
from aiteam.api.event_bus import EventBus
from aiteam.api.schemas import (
    APIListResponse,
    APIResponse,
    ChannelCursorAdvance,
    ChannelMessageCreate,
    ChannelSendResponse,
    SkippedWake,
)
from aiteam.api.wake_push import receipts
from aiteam.api.wake_push.entry import WakeOrigin, WakeReceipt, on_inbox_ack, wake_on_message
from aiteam.clock import utc_now
from aiteam.services.notices import ledger
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import (
    CHANNEL_NAME_PATTERN,
    ChannelInboxCursorExpiredError,
    ChannelInboxPage,
    ChannelMessage,
    RouteSurface,
    WakeChannelMessage,
)

logger = logging.getLogger(__name__)

# A slow registry or a locked ledger must not hold a stored message's reply open.
_WAKE_RECEIPT_SECONDS = 0.25

router = APIRouter(prefix="/api/channels", tags=["channels"])
# Sync face of these routes (aiteam.sync.surface): Channel messages are append-only; read cursors only move forward.
ROUTE_SURFACE = RouteSurface.shared(offline_ok=True)

# Both patterns are matched against the whole string: with match() and "$", a
# trailing newline slipped through. The channel pattern is aiteam.types.CHANNEL_NAME_PATTERN.
# Older clients can still name a historical read cursor explicitly.
_READER_PATTERN = re.compile(r"[a-zA-Z0-9_\-]{1,100}")


def _validate_channel(channel: str) -> None:
    """Validate channel name format."""
    if not CHANNEL_NAME_PATTERN.fullmatch(channel):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid channel format '{channel}'. "
                "Expected: 'team:<name>', 'project:<id>', or 'global'"
            ),
        )


def _validate_reader(reader: str) -> None:
    """The inbox lookup accepts the same exact name spellings as existing cursors."""
    if not _READER_PATTERN.fullmatch(reader or ""):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid reader '{reader}'. 请填写会话名"
                "（字母/数字/连字符/下划线，1-100 字符）"
            ),
        )


def _infer_project_id(channel: str, explicit: str | None) -> str | None:
    """Use the explicit project or a project channel. A broadcast may have neither."""
    if explicit and explicit.strip():
        return explicit.strip()
    if channel.startswith("project:"):
        return channel.split(":", 1)[1]
    return None


# 未读查询放在最前注册：它是单段路径，与两段的 /{channel}/messages 不同形，但注册在
# 前可以从根上排除被 {channel} 通配吃掉的可能——一旦被吃掉，_validate_channel 会把它
# 判成非法频道返回 400，而 hook 侧对失败是静默降级的，最终表现为"徽章从来不亮"，
# 没有任何日志指向真正的原因。
@router.get("/unread", response_model=APIResponse[dict])
async def get_channel_unread(
    request: Request,
    project_id: str = Query(description="归属项目 id；不支持不传查全部"),
    reader: str = Query(default="", description="自己的会话名，Claude Code 可省略"),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """某读者在某项目下的逐频道未读计数。

    **纯读**：不写库、不 emit 事件。缺水位按 epoch 计（全部算未读）且不补写水位行——
    取摘要绝不等于已读，只有显式调 read-cursor 才推进。
    """
    if reader:
        _validate_reader(reader)
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id 必填，不支持不传查全部")

    try:
        channels, truncated, reader = await repo.count_inbox_unread(
            reader, project_id, session_id=request.headers.get(SESSION_HEADER, ""),
        )
    except LookupError as exc:
        raise HTTPException(400, "无法确认本项目中的收件会话，请传 reader（自己的会话名）。") from exc
    return APIResponse(
        data={
            "reader": reader,
            "project_id": project_id,
            "total": sum(c["count"] for c in channels),
            "channels": channels,
            # 命中扫描上限时如实上报：少算的未读与"没有未读"在界面上分不开
            "truncated": truncated,
        }
    )


@router.post("/{channel}/read-cursor", response_model=APIResponse[dict])
async def advance_channel_cursor(
    channel: str,
    payload: ChannelCursorAdvance,
    request: Request,
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[dict]:
    """推进已读水位到调用方实际读到的那一条。

    幂等且单调：传入时间早于或等于现有水位时不动，返回 advanced=false。水位回退会让
    已读消息重新变未读，比不推进更糟。

    推进之后当场按点名检测器重查该读者在该项目的点名提示（E10）：读完的清掉，
    只读了一部分的保留并更新剩余条数，不必等这个宿主的下一次用户提示。
    """
    _validate_channel(channel)
    if payload.reader:
        _validate_reader(payload.reader)
    if not payload.project_id:
        raise HTTPException(status_code=400, detail="project_id 必填")

    try:
        cursor, advanced, inbox_names = await repo.ack_inbox(
            reader=payload.reader,
            channel=channel,
            project_id=payload.project_id,
            last_read_at=payload.last_read_at,
            session_id=request.headers.get(SESSION_HEADER, ""),
        )
    except LookupError as exc:
        raise HTTPException(400, "无法确认本项目中的收件会话，请传 reader（自己的会话名）。") from exc
    if advanced:
        try:
            await on_inbox_ack(repo, payload.project_id, channel, cursor.reader)
        except Exception:  # noqa: BLE001 - withdrawal cannot undo a committed read
            logger.warning("Codex wake withdrawal failed after a channel ACK")
    try:
        await ledger.recheck_mentions(repo, cursor.reader, payload.project_id, inbox_names=inbox_names)
    except Exception:  # noqa: BLE001 - the cursor already moved; the notice ledger must not fail the ack
        logger.warning("mention notice recheck failed after a read cursor ack", exc_info=True)
    return APIResponse(
        data={
            "reader": cursor.reader,
            "channel": cursor.channel,
            "project_id": cursor.project_id,
            "last_read_at": cursor.last_read_at,
            "advanced": advanced,
        }
    )


@router.post("/{channel}/messages", response_model=ChannelSendResponse[ChannelMessage], status_code=201)
async def send_channel_message(
    channel: str,
    payload: ChannelMessageCreate,
    request: Request,
    repo: StorageRepository = Depends(get_repository),
    event_bus: EventBus = Depends(get_event_bus),
) -> ChannelSendResponse[ChannelMessage] | JSONResponse:
    """Send a message to a channel.

    Channel formats:
    - team:<name>: Send to a specific team channel
    - project:<id>: Send to a project-wide channel
    - global: Broadcast to all teams

    A bad address rejects the entire send (400) and returns all rejected mentions.
    Stored messages can include absent holders or names unverified on a sync node.
    ``wake_skipped`` lists known refusals before transport.
    If ``wake_pending`` is true, more decisions can follow in the delivery log.
    """
    _validate_channel(channel)
    project_id = _infer_project_id(channel, payload.project_id)
    try:
        decision = await check_send(
            repo, project_id, payload.mentions, payload.sender, request.headers.get(SESSION_HEADER, ""),
        )
    except Exception as exc:
        logger.warning("Channel recipient lookup failed before storage", exc_info=True)
        raise HTTPException(503, "暂时无法核实信道身份，消息未发送，请稍后重试。") from exc
    if decision.rejected:
        return JSONResponse(status_code=400, content={
            "success": False, "error": "消息未发送，请修改被拒绝的点名后重试。", "rejected": decision.rejected,
        })
    msg = await repo.create_channel_message(
        channel=channel,
        sender=decision.sender,
        content=payload.content,
        mentions=payload.mentions,
        metadata=payload.metadata,
        project_id=project_id,
    )
    # Broadcast via EventBus so Dashboard receives it in real-time
    try:
        await event_bus.emit(
            event_type="channel.message",
            source=f"channel:{channel}",
            data={
                "id": msg.id,
                "channel": channel,
                "sender": msg.sender,
                "content": payload.content,
                "mentions": msg.mentions,
            },
        )
    except Exception:
        logger.warning("EventBus broadcast failed for channel message", exc_info=True)

    logger.info("Channel message sent to '%s' by '%s'", channel, msg.sender)
    receipt = wake_on_message(repo, msg, WakeOrigin.of_channel_request(request))
    response = ChannelSendResponse(data=msg, message="Message stored", unheld=decision.unheld)
    if msg.mentions:
        await _attach_receipt(repo, response, receipt)
    return response


async def _attach_receipt(repo: StorageRepository, response: ChannelSendResponse[ChannelMessage],
                          receipt: WakeReceipt | None) -> None:
    """Return the latest available facts within the original send budget, without awaiting the CLI."""
    if receipt is None:
        response.wake_note = "消息已保存，未安排唤醒。请检查本机唤醒开关与宿主是否可用。"
        return
    msg = response.data
    if msg.project_id:
        response.wake_lookup = {"message_id": msg.id, "project_id": msg.project_id}
    try:
        async with asyncio.timeout(_WAKE_RECEIPT_SECONDS):
            await receipt.ready.wait()
            if msg.project_id and receipt.has_codex_target:
                response.codex_wakes = await receipts.inventory(
                    WakePushStore(repo.db_url), msg.project_id, utc_now(), message_id=msg.id, limit=200,
                    presence=receipt.presence,
                )
    except TimeoutError:
        pass
    except Exception:  # noqa: BLE001 - a failed lookup cannot undo a stored send
        logger.warning("Codex receipt unavailable for a stored channel message", exc_info=True)
    response.wake_pending = not receipt.ready.is_set()
    response.wake_skipped = [SkippedWake(mention=name, reason=reason) for name, reason in receipt.skipped]
    if response.wake_pending:
        response.wake_note = "唤醒判定尚未完成，请稍后按消息编号复查。"
    elif not receipt.scheduled:
        response.wake_note = "未安排唤醒。请查看跳过原因，核对收件人和目标宿主的唤醒开关。"
    elif receipt.has_codex_target:
        response.wake_note = (
            "请用 channel_who 复查 wake_lookup 指定的消息。turn_started 表示根会话提示钩子已确认匹配的唤醒。"
        )


@router.get("/{channel}/messages", response_model=APIListResponse[WakeChannelMessage | ChannelMessage])
async def read_channel_messages(
    channel: str,
    since: datetime | None = Query(default=None, description="Return messages after this timestamp (ISO 8601)"),
    limit: int = Query(default=50, ge=1, le=200),
    wake_id: str | None = Query(default=None, min_length=36, max_length=36),
    wake_offset: int = Query(default=0, ge=0),
    project_id: str = Query(default="", max_length=64),
    repo: StorageRepository = Depends(get_repository),
) -> APIListResponse[WakeChannelMessage | ChannelMessage]:
    """Read messages from a channel with optional incremental pull via 'since' parameter."""
    _validate_channel(channel)
    if wake_id is not None or wake_offset:
        if not wake_id or not project_id or since is not None:
            raise HTTPException(400, "A grouped read needs a wake ID and project, without since")
        messages, total = await repo.unread_wake_messages(
            project_id, channel, wake_id, limit=limit, offset=wake_offset,
        )
        return APIListResponse(data=messages, total=total)
    messages = await repo.list_channel_messages(channel=channel, since=since, limit=limit)
    return APIListResponse(data=messages, total=len(messages))


@router.get("/{channel}/inbox", response_model=APIResponse[ChannelInboxPage])
async def read_channel_inbox(
    channel: str,
    project_id: str = Query(description="Project ID; required for inbox isolation"),
    reader: str = Query(description="Recipient role identifier"),
    sender: str = Query(description="Exact sender role identifier"),
    since: datetime | None = Query(default=None, description="Initial exclusive UTC timestamp lower bound"),
    cursor: str = Query(
        default="", max_length=4096, description="Scope-bound insertion cursor; takes precedence over since",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    repo: StorageRepository = Depends(get_repository),
) -> APIResponse[ChannelInboxPage]:
    """Read a project-scoped inbox page without acknowledging any messages."""
    _validate_channel(channel)
    _validate_reader(reader)
    _validate_reader(sender)
    if not project_id.strip():
        raise HTTPException(status_code=400, detail="project_id is required")
    try:
        page = await repo.list_channel_inbox(
            channel=channel,
            project_id=project_id,
            reader=reader,
            sender=sender,
            since=since,
            cursor=cursor,
            limit=limit,
        )
    except ChannelInboxCursorExpiredError as exc:
        raise HTTPException(status_code=409, detail="cursor_expired") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return APIResponse(data=page)


@router.get("/mentions/{agent_name}", response_model=APIListResponse[ChannelMessage])
async def get_mentions(
    agent_name: str,
    limit: int = Query(default=50, ge=1, le=200),
    repo: StorageRepository = Depends(get_repository),
) -> APIListResponse[ChannelMessage]:
    """Get channel messages that @mention a specific agent."""
    messages = await repo.list_channel_mentions(agent_name=agent_name, limit=limit)
    return APIListResponse(data=messages, total=len(messages))
