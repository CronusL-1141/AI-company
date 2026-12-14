"""E10 aggregates a session's unread inbox into one notice (channel-single-name §3.5).

The notice's clear call uses the current name from the same inbox read. A hook
that arrives before an identity row exists can still see its host's old shared mail.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiteam.services.notices.detectors import DetectContext, Finding, Scope
from aiteam.types import HarnessId

if TYPE_CHECKING:
    from aiteam.types import Notice

MAX_CHANNELS = 3
EXCERPT_CHARS = 80
IDENT_CHARS = 80
MENTION = "channel_mention"
_HARNESS_BY_NOTICE_HOST = {"cc": HarnessId.CLAUDE_CODE, "codex": HarnessId.CODEX}


@dataclass(frozen=True)
class MentionInbox:
    """A notice bound to a session, or a host's legacy inbox before identity registration."""

    reader: str
    session_id: str = ""

    def prefix(self, project_id: str) -> str:
        """A key's newest-message timestamp follows this inbox prefix."""
        if self.session_id:
            return f"{MENTION}_session:{project_id}:{self.session_id}:"
        return f"{MENTION}_legacy:{self.reader}:{project_id}:"


def legacy_mention_reader(host: str) -> str:
    """The old shared name passed by this host's unread hook."""
    from aiteam.api.channel_identity import shared_name_of

    harness = _HARNESS_BY_NOTICE_HOST.get(host)
    return shared_name_of(harness) if harness else ""


async def prompt_mention_inbox(repo, *, host: str, session_id: str, project_id: str,
                               hook_reader: str) -> MentionInbox | None:
    """Select this prompt's session inbox or the hook's legacy shared reader."""
    from aiteam.storage.channel_identities import ChannelIdentityStore

    if not project_id:
        return None
    identity = await ChannelIdentityStore(repo.db_url).get(session_id) if session_id else None
    if identity is not None and identity.project_id == project_id:
        return MentionInbox(identity.name, session_id)
    if hook_reader and hook_reader == legacy_mention_reader(host):
        return MentionInbox(hook_reader)
    return None


def offered(row: Notice, inbox: MentionInbox | None, project_id: str) -> bool:
    """Match E10 to the inbox chosen for the request; leave other entries to the ledger."""
    return row.catalog_id != MENTION or (inbox is not None and row.key.startswith(inbox.prefix(project_id)))


def _quote(value: object, limit: int) -> str:
    from aiteam.services.notices.render import clean_text

    return json.dumps(clean_text(value)[:limit], ensure_ascii=False)


def _overflow(channels: list[dict], truncated: bool) -> list[str]:
    hidden = len(channels) - MAX_CHANNELS
    lines = [f"- {hidden} more channel(s) unread: channel_unread lists all of them"] if hidden > 0 else []
    if truncated:
        lines.append("- scan limit reached: the real count may be higher")
    return lines


def render_details(reader: str, project_id: str, channels: list[dict], truncated: bool) -> str:
    """Language-neutral per-channel instructions for the model note."""
    lines = []
    for entry in channels[:MAX_CHANNELS]:
        channel = str(entry.get("channel") or "")
        lines.append(
            f"- channel={_quote(channel, 200)} sender={_quote(entry.get('latest_sender'), IDENT_CHARS)} "
            f"count={int(entry.get('count') or 0)} latest={_quote(entry.get('latest_excerpt'), EXCERPT_CHARS)}"
        )
        lines.append(
            f"  channel_read(channel={json.dumps(channel, ensure_ascii=False)}) then "
            f"channel_read_ack(channel={json.dumps(channel, ensure_ascii=False)}, "
            f"reader={json.dumps(reader)}, project_id={json.dumps(project_id)}, "
            "last_read_at=<created_at of the last message you read>)"
        )
    return "\n".join(lines + _overflow(channels, truncated))


class ChannelMentionDetector:
    """One open E10 key per inbox. A newer message gets a fresh delivery key."""

    name = "channels"
    catalog_ids = (MENTION,)
    timing = frozenset({"prompt"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return bool(ctx.mention_inbox and ctx.project_id)

    def scope(self, ctx: DetectContext) -> Scope:
        inbox = ctx.mention_inbox
        return Scope(prefixes=(inbox.prefix(ctx.project_id),), project_id=ctx.project_id) if inbox else Scope()

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        inbox = ctx.mention_inbox
        if inbox is None:
            return []
        if inbox.session_id:
            channels, truncated, reader = await ctx.repo.count_inbox_unread(
                "", ctx.project_id, session_id=inbox.session_id,
            )
        else:
            reader = inbox.reader
            channels, truncated = await ctx.repo.count_channel_unread(reader, ctx.project_id)
        channels = [entry for entry in channels if int(entry.get("count") or 0) > 0]
        return [_finding(ctx, inbox, reader, channels, truncated)] if channels else []


def _finding(ctx: DetectContext, inbox: MentionInbox, reader: str,
             channels: list[dict], truncated: bool) -> Finding:
    latest = max(channels, key=lambda entry: entry["latest_at"])
    latest_at = latest["latest_at"]
    stamp = latest_at.isoformat() if hasattr(latest_at, "isoformat") else str(latest_at)
    multi = len(channels) > 1
    params: dict[str, object] = {
        "channel": latest.get("channel") or "?",
        "channel_count": len(channels),
        "n": sum(int(entry.get("count") or 0) for entry in channels),
        "latest_sender" if multi else "sender": latest.get("latest_sender") or "?",
        "details": render_details(reader, ctx.project_id, channels, truncated),
    }
    return Finding(
        catalog_id=MENTION, key=inbox.prefix(ctx.project_id) + stamp, params=params,
        variant="multi" if multi else "", project_id=ctx.project_id, session_id=inbox.session_id,
        host=ctx.host,
    )
