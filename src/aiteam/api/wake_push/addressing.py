"""Address one stored mention to its project-local session, if it can receive a wake."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial

from aiteam.api import codex_views, session_presence
from aiteam.api.channel_recipients import resolve_mention
from aiteam.api.wake_push.specs import SourceSpec
from aiteam.api.wake_push.transport import Target
from aiteam.ids import new_id
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import (
    ChannelPresence,
    ChannelSessionIdentity,
    HarnessId,
    WakeReason,
    WakeSender,
    mention_target,
)


@dataclass(frozen=True)
class Addressed:
    """The target and its current display name, or why it could not be reached."""

    target: Target | None = None
    name: str = ""
    reason: WakeReason | None = None


async def address(identities: ChannelIdentityStore, presence: session_presence.Presence,
                  *, project_id: str, mention: str, holder: ChannelSessionIdentity | None,
                  sender: WakeSender, spec: SourceSpec,
                  live: frozenset[HarnessId]) -> Addressed | None:
    """Resolve the name and gate delivery. An off host leaves no trace."""
    recipient = resolve_mention(mention, project_id, holder)
    # A local send can store mail just as the validated name becomes an old
    # name. Its unread mail (including this message) follows its current holder.
    renamed = spec.allow_renamed_recipient and recipient.reason == "renamed"
    identity = recipient.holder
    if identity is None or (recipient.reason and not renamed):
        window = codex_views.is_window_handle(presence.windows, mention_target(mention))
        return Addressed(reason=WakeReason.CODEX_WINDOW_UNKNOWN if window else WakeReason.NO_HOLDER)
    if identity.harness not in live:
        return None
    if sender == WakeSender.UNKNOWN and not spec.allow_unknown_sender:
        return Addressed(reason=WakeReason.UNKNOWN_SOURCE)
    if identity.harness == sender.harness:
        return Addressed(reason=WakeReason.SAME_HARNESS)
    state = presence.state(identity)
    if state != ChannelPresence.PRESENT:
        unknown_window = identity.harness == HarnessId.CODEX and state == ChannelPresence.UNKNOWN
        return Addressed(reason=WakeReason.CODEX_WINDOW_UNKNOWN if unknown_window else WakeReason.NO_CANDIDATE)
    config_dir = presence.registry_folder(identity.session_id) if identity.harness == HarnessId.CLAUDE_CODE else None
    target = Target(session_id=identity.session_id, harness=identity.harness, project_id=project_id,
                    cwd=identity.cwd, config_dir=config_dir)
    if identity.harness == HarnessId.CODEX:
        codex = await _codex_target(identities, presence, target, spec.advance_on_turn)
        if codex is None:
            return Addressed(reason=WakeReason.CODEX_WINDOW_UNKNOWN)
        target = codex
    return Addressed(target=target, name=identity.name)


async def _codex_target(identities: ChannelIdentityStore, presence: session_presence.Presence,
                        target: Target, direct: bool) -> Target | None:
    session_id = target.session_id
    view = codex_views.selected(presence.windows, session_id)
    if view is None:
        return None
    owner, = presence.windows.targets[session_id]
    # Only a standalone front end and its lock owner are the same process.
    # The final binding check re-reads this owner's environment and locks.
    host = (owner.pid, owner.process_start_token) if owner.kind == "standalone" else None
    read_home = partial(identities.codex_home_dir, host=host)
    return replace(target, config_dir=await read_home(session_id),
                   codex_window=owner, display=view, codex_sqlite_home=owner.sqlite_home,
                   receipt_id=new_id() if direct else None, window_id=codex_views.public_id(view),
                   read_home=read_home)
