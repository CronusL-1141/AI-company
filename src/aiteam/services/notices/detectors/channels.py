"""E10 channel_mention and E36 channel_shared_mention: someone mentioned a name this session reads.

A prompt's session reads the mentions of each of its names (base name, declared
name, task) and of its host's shared name (wake design §4.6, §14 A):

* its own names: the full notice, bound to the session, whose clear call names
  the mentioned name;
* the shared name, while the session declared neither a name nor a task: the
  full notice as it always was, one per host;
* the shared name, once the session declared a name or a task: E36, a count line
  per session without a clear call (the mention may be for another session).

A session is offered a mention notice only through a name it reads at that moment
(``offered``): a name it gave up, or passed on, no longer reaches it.

Reuses ``count_channel_unread`` (pure read, never advances a cursor). The model
note of a full notice carries per channel the read call and the clear call with
every argument filled in except ``last_read_at``, which must be the message the
model actually read. A key's prefix tells whose notice it is; every key format
is written here alone.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiteam.services.notices.detectors import DetectContext, Finding, Scope

if TYPE_CHECKING:
    from aiteam.types import Notice

MAX_CHANNELS = 3
EXCERPT_CHARS = 80
IDENT_CHARS = 80
MENTION = "channel_mention"
SHARED_MENTION = "channel_shared_mention"


@dataclass(frozen=True, order=True)
class MentionReader:
    """One name whose mentions a session is told of, and how.

    ``session_id`` binds the notice to the session the name belongs to; it is
    empty for a shared name told in full, whose notice belongs to the host.
    ``counted``: a shared name the session only sees counted (E36, always bound).
    """

    name: str
    session_id: str = ""
    counted: bool = False

    def prefix(self, project_id: str) -> str:
        """The key prefix of this reader's notices in the project (stamp of the newest mention follows)."""
        bound = f"{self.session_id}:" if self.session_id else ""
        return _name_prefix(SHARED_MENTION if self.counted else MENTION, self.name, project_id) + bound

    @classmethod
    def of_row(cls, catalog_id: str, name: str, session_id: str) -> MentionReader:
        """The reader an open notice row was found for."""
        return cls(name, session_id, counted=catalog_id == SHARED_MENTION)


def _name_prefix(catalog_id: str, name: str, project_id: str) -> str:
    return f"{catalog_id}:{name}:{project_id}:"


def name_prefixes(name: str, project_id: str) -> tuple[str, ...]:
    """Key prefixes of every notice of ``name`` in the project, whichever session it is bound to."""
    return tuple(_name_prefix(catalog_id, name, project_id) for catalog_id in (MENTION, SHARED_MENTION))


async def mention_readers(repo, *, session_id: str, project_id: str,
                          hook_reader: str | None = None) -> tuple[MentionReader, ...]:
    """The names a session reads now: those of its identity row, and its host's shared name.

    ``hook_reader`` is the name a prompt's hook passed, its host's shared name (I21);
    None, outside a prompt, takes the shared name of the identity row's host.
    Without an identity row in this project (a session not seen yet) the hook's
    name is read as it always was.
    """
    from aiteam.api.channel_identity import SHARED_NAMES, shared_name_of
    from aiteam.storage.channel_identities import ChannelIdentityStore

    identity = await ChannelIdentityStore(repo.db_url).get(session_id) if session_id and project_id else None
    if identity is None or identity.project_id != project_id:
        return (MentionReader(hook_reader),) if hook_reader else ()
    shared = shared_name_of(identity.harness) if hook_reader is None else hook_reader
    readers = [MentionReader(name, session_id) for name in identity.names]
    if shared and shared not in identity.names:
        counted = shared in SHARED_NAMES and not identity.answers_shared_name
        readers.append(MentionReader(shared, session_id, counted=True) if counted else MentionReader(shared))
    return tuple(readers)


def offered(row: Notice, readers: tuple[MentionReader, ...], project_id: str) -> bool:
    """Whether a session reading through ``readers`` may be offered this open notice.

    A mention notice only through one of them: not the notice of a name the session
    gave up while the notice stayed open, nor the host's full notice of a shared
    name the session now only sees counted. Every other notice is not this rule's.
    """
    if row.catalog_id not in (MENTION, SHARED_MENTION):
        return True
    return row.key.startswith(tuple(reader.prefix(project_id) for reader in readers))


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


def render_counts(channels: list[dict], truncated: bool) -> str:
    """Per channel the unread count only: no sender, excerpt or clear call."""
    lines = [f"- channel={_quote(entry.get('channel'), 200)} count={int(entry.get('count') or 0)}"
             for entry in channels[:MAX_CHANNELS]]
    return "\n".join(lines + _overflow(channels, truncated))


class ChannelMentionDetector:
    """One key per reader, project (and bound session) and newest mention; a newer message is a new key."""

    name = "channels"
    catalog_ids = (MENTION, SHARED_MENTION)
    timing = frozenset({"prompt"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return bool(ctx.readers and ctx.project_id)

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=tuple(reader.prefix(ctx.project_id) for reader in ctx.readers))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        names = sorted({reader.name for reader in ctx.readers})
        counted = await asyncio.gather(*(ctx.repo.count_channel_unread(name, ctx.project_id) for name in names))
        unread = dict(zip(names, counted, strict=True))
        findings = []
        for reader in ctx.readers:
            channels, truncated = unread[reader.name]
            channels = [entry for entry in channels if int(entry.get("count") or 0) > 0]
            if channels:
                findings.append(_finding(ctx, reader, channels, truncated))
        return findings


def _finding(ctx: DetectContext, reader: MentionReader, channels: list[dict], truncated: bool) -> Finding:
    latest = max(channels, key=lambda entry: entry["latest_at"])
    latest_at = latest["latest_at"]
    stamp = latest_at.isoformat() if hasattr(latest_at, "isoformat") else str(latest_at)
    channel_count = len(channels)
    multi = channel_count > 1
    params: dict[str, object] = {
        "channel": latest.get("channel") or "?",
        "channel_count": channel_count,
        "n": sum(int(entry.get("count") or 0) for entry in channels),
    }
    if reader.counted:
        catalog_id = SHARED_MENTION
        params.update(reader=reader.name, details=render_counts(channels, truncated))
    else:
        catalog_id = MENTION
        # Keep the single-channel line's existing limit; the multi-channel line fits longer session names.
        params["latest_sender" if multi else "sender"] = latest.get("latest_sender") or "?"
        params["details"] = render_details(reader.name, ctx.project_id, channels, truncated)
    return Finding(
        catalog_id=catalog_id, key=reader.prefix(ctx.project_id) + stamp, params=params,
        variant="multi" if multi else "", project_id=ctx.project_id, session_id=reader.session_id,
        # A shared name belongs to its host's exit hook; a session's names to the session's host.
        host=ctx.host,
    )
