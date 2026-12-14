"""Channel unread summaries and per-name read watermarks."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import ensure_utc
from aiteam.storage.channel_identities import reader_identity
from aiteam.storage.connection import begin_write
from aiteam.storage.models import ChannelMessageModel, ChannelReadCursorModel
from aiteam.types import ChannelReadCursor


def channel_cursor_covers_mention(project_id, channel, mention, created_at):
    """A read-only SQL predicate for the cursor of the name addressed by a message."""
    cursor = ChannelReadCursorModel
    return select(1).where(
        cursor.project_id == project_id,
        cursor.channel == channel,
        or_(mention == cursor.reader, mention == "@" + cursor.reader),
        cursor.last_read_at >= created_at,
    ).correlate_except(cursor).exists()


def _summarize_unread(rows: Iterable[ChannelMessageModel]) -> list[dict[str, Any]]:
    """Build channel summaries from unread messages ordered newest first."""
    per_channel: dict[str, dict[str, Any]] = {}
    for row in rows:
        summary = per_channel.get(row.channel)
        if summary is None:
            lines = (row.content or "").strip().splitlines()
            summary = per_channel[row.channel] = {
                "channel": row.channel,
                "count": 0,
                "latest_sender": row.sender,
                "latest_excerpt": lines[0][:80] if lines else "",
                "latest_at": ensure_utc(row.created_at),
            }
        summary["count"] += 1
    return sorted(per_channel.values(), key=lambda row: row["latest_at"], reverse=True)


async def advance_name_cursor(
    session: AsyncSession, reader: str, channel: str, project_id: str, last_read_at: datetime,
) -> tuple[ChannelReadCursor, bool]:
    """Advance one cursor under the caller's write transaction."""
    row = await session.get(ChannelReadCursorModel, (reader, channel, project_id))
    if row is None:
        row = ChannelReadCursorModel(reader=reader, channel=channel, project_id=project_id, last_read_at=last_read_at)
        session.add(row)
        return row.to_pydantic(), True
    if ensure_utc(last_read_at) <= ensure_utc(row.last_read_at):
        return row.to_pydantic(), False
    row.last_read_at = last_read_at
    return row.to_pydantic(), True


class _InboxReader(NamedTuple):
    name: str
    inbox_names: tuple[str, ...]
    is_session: bool


async def _resolve_reader(session: AsyncSession, project_id: str, reader: str, session_id: str) -> _InboxReader:
    identity = await reader_identity(session, project_id, reader=reader, session_id=session_id)
    if identity is not None:
        return _InboxReader(reader or identity.name, identity.inbox_names, True)
    if reader:
        return _InboxReader(reader, (reader,), False)
    raise LookupError("No channel identity for this session in this project")


async def _begin_read_snapshot(session: AsyncSession) -> None:
    # SQLite's legacy transaction mode does not start a snapshot for SELECT.
    # A unit of work already provides one through its savepoint.
    if session.get_bind().dialect.name == "sqlite" and not session.in_nested_transaction():
        await session.execute(text("BEGIN"))


def _addressed_reader_names(names: tuple[str, ...], *, unread_only: bool):
    """Select individual inbox names addressed by a message's original mentions."""
    msg = ChannelMessageModel
    safe_json = case((func.json_valid(msg.mentions), msg.mentions), else_="[]")
    mentions = func.json_each(safe_json).table_valued("value", "type", joins_implicitly=True)
    mention = mentions.c.value
    reader = case((func.substr(mention, 1, 1) == "@", func.substr(mention, 2)), else_=mention)
    targets = select(reader).select_from(mentions).where(
        func.json_type(safe_json) == "array", mentions.c.type == "text", reader.in_(names),
    )
    if unread_only:
        targets = targets.where(~channel_cursor_covers_mention(msg.project_id, msg.channel, reader, msg.created_at))
    return targets


async def count_unread(
    session: AsyncSession, reader: str, project_id: str, *, session_id: str, limit: int,
) -> tuple[list[dict[str, Any]], bool, str]:
    """Count unique unread messages from the reader's current inbox."""
    await _begin_read_snapshot(session)
    scope = await _resolve_reader(session, project_id, reader, session_id)
    summaries, truncated = await count_unread_for_names(session, project_id, scope.inbox_names, limit=limit)
    return summaries, truncated, scope.name


async def count_unread_for_names(
    session: AsyncSession, project_id: str, names: tuple[str, ...], *, limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Summarize the newest unique unread messages addressed to these names."""
    msg = ChannelMessageModel
    unread = _addressed_reader_names(names, unread_only=True).correlate(msg).exists()
    query = select(msg).where(msg.project_id == project_id, unread).order_by(msg.created_at.desc()).limit(limit + 1)
    rows = (await session.scalars(query)).all()
    return _summarize_unread(rows[:limit]), len(rows) > limit


async def count_arrivals(
    session: AsyncSession, reader: str, project_id: str, since: datetime, *, session_id: str,
) -> int:
    """Count recently arrived messages once, independent of their read watermarks."""
    await _begin_read_snapshot(session)
    scope = await _resolve_reader(session, project_id, reader, session_id)
    msg = ChannelMessageModel
    addressed = _addressed_reader_names(scope.inbox_names, unread_only=False).correlate(msg).exists()
    query = select(func.count()).select_from(msg).where(msg.project_id == project_id, msg.created_at > since, addressed)
    return (await session.scalar(query)) or 0


async def acknowledge(
    session: AsyncSession, reader: str, channel: str, project_id: str, last_read_at: datetime, *, session_id: str,
) -> tuple[ChannelReadCursor, bool, tuple[str, ...]]:
    """Resolve inbox ownership under the same write lock that advances its cursors."""
    if session.get_bind().dialect.name == "sqlite":
        await begin_write(session)
    scope = await _resolve_reader(session, project_id, reader, session_id)
    if not scope.is_session:
        cursor, advanced = await advance_name_cursor(session, scope.name, channel, project_id, last_read_at)
        return cursor, advanced, scope.inbox_names

    msg = ChannelMessageModel
    names = _addressed_reader_names(scope.inbox_names, unread_only=True).select_from(msg).where(
        msg.project_id == project_id, msg.channel == channel, msg.created_at <= last_read_at,
    ).distinct()
    advanced = False
    for name in await session.scalars(names):
        _, moved = await advance_name_cursor(session, name, channel, project_id, last_read_at)
        advanced |= moved

    row = await session.get(ChannelReadCursorModel, (scope.name, channel, project_id))
    # The requested name may have no eligible messages while another name advances.
    # Report the requested boundary without synthesizing a row for that name.
    cursor = row.to_pydantic() if row is not None else ChannelReadCursor(
        reader=scope.name, channel=channel, project_id=project_id, last_read_at=ensure_utc(last_read_at),
    )
    return cursor, advanced, scope.inbox_names
