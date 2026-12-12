"""Who one mention of a message wakes (docs/wake-layer-relocation-design.md section 4.7).

In order: the holders of the name or task (``no_holder``); drop the holders on a
host whose pushes do not run (all dropped: nothing is recorded, that side leaves
no trace); local API calls with no host may reach either host. Drop the holders
on the sender's host (``same_harness``) and those not present (``no_candidate``).
One left is the target (``sole``). Several are told apart by the conversation: the
latest sender on this channel among their hosts' sessions (``channel``; one that
is not a candidate ends the search, no earlier sender stands in), else the only
one of them that sent anywhere in the project lately (``project``); otherwise
``ambiguous``. The message's project is the entry's to check (``no_project``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from aiteam.api import session_presence
from aiteam.api.channel_identity import Address, holders
from aiteam.api.wake_push.specs import SourceSpec
from aiteam.api.wake_push.transport import Target
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import ChannelPresence, ChannelSessionIdentity, HarnessId, WakeLevel, WakeReason, WakeSender

# How long a session's send on a channel tells the conversation apart.
TAKEOVER_WINDOW_HOURS = 12


@dataclass(frozen=True)
class Addressed:
    """A mention's target and how it was told, or why there is none."""

    target: Target | None = None
    level: WakeLevel | None = None
    reason: WakeReason | None = None


async def address(identities: ChannelIdentityStore, bindings: WakePushStore, presence: session_presence.Presence,
                  *, project_id: str, channel: str, mention: Address, sender: WakeSender,
                  spec: SourceSpec, live: frozenset[HarnessId], now: datetime) -> Addressed | None:
    """The mention's target, or the reason it has none; None when only switched-off hosts hold it."""
    held = await holders(identities, project_id, mention, presence)
    if not held:
        return Addressed(reason=WakeReason.NO_HOLDER)
    held = [(identity, state) for identity, state in held if identity.harness in live]
    if not held:
        return None
    if sender == WakeSender.UNKNOWN and not spec.allow_unknown_sender:
        return Addressed(reason=WakeReason.UNKNOWN_SOURCE)
    held = [(identity, state) for identity, state in held if identity.harness != sender.harness]
    if not held:
        return Addressed(reason=WakeReason.SAME_HARNESS)
    present = [identity for identity, state in held if state == ChannelPresence.PRESENT]
    if not present:
        return Addressed(reason=WakeReason.NO_CANDIDATE)
    chosen, level = await _choose(bindings, present, project_id, channel, now)
    if chosen is None:
        return Addressed(reason=WakeReason.AMBIGUOUS)
    config_dir = (presence.registry_folder(chosen.session_id) if chosen.harness == HarnessId.CLAUDE_CODE
                  else await identities.codex_home_dir(chosen.session_id))
    target = Target(session_id=chosen.session_id, harness=chosen.harness, project_id=project_id,
                    cwd=chosen.cwd, config_dir=config_dir)
    return Addressed(target=target, level=level)


async def _choose(bindings: WakePushStore, present: list[ChannelSessionIdentity], project_id: str, channel: str,
                  now: datetime) -> tuple[ChannelSessionIdentity | None, WakeLevel | None]:
    if len(present) == 1:
        return present[0], WakeLevel.SOLE
    by_id = {identity.session_id: identity for identity in present}
    since = now - timedelta(hours=TAKEOVER_WINDOW_HOURS)
    latest = await bindings.latest_sender(project_id, channel, {identity.harness for identity in present}, since)
    if latest is not None:
        return (by_id[latest], WakeLevel.CHANNEL) if latest in by_id else (None, None)
    recent = await bindings.recent_senders(project_id, by_id, since)
    if len(recent) == 1:
        return by_id[recent.pop()], WakeLevel.PROJECT
    return None, None
