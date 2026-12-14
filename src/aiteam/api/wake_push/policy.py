"""Whether a chosen target receives a LAN pointer now (wake-native-local-design §3.8).

For a target session S and channel C, in this order:

* ``thread_pending`` (Codex only, first): a push written to the thread has seen no
  turn of it since, on any channel (a queued input waits for the user's next one: at
  most one in flight);
* ``awaiting_read``: S was attempted on C less than MERGE_MINUTES ago and has not
  read C since (channel_read or channel_read_ack completed);
* ``fanout_cap``: the message already has FANOUT_CAP targets.

The entry runs the policy and the reservation under one process lock so two
messages cannot both pass a merge rule for the same session.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from aiteam.api.wake_push.transport import Target
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeReason

MERGE_MINUTES = 30
FANOUT_CAP = 4


async def held_back(store: WakePushStore, target: Target, channel: str, now: datetime, *,
                    targets_so_far: int) -> WakeReason | None:
    """Why the LAN pointer is held back, or None if it can be sent."""
    session_id = target.session_id
    if target.harness == HarnessId.CODEX and await store.unturned_write(session_id):
        return WakeReason.THREAD_PENDING
    binding = await store.binding(target.project_id, channel, session_id)
    last = await store.last_attempt(session_id, target.project_id, channel)
    read_at = binding.read_at if binding is not None else None
    if last is not None and last > now - timedelta(minutes=MERGE_MINUTES) and (read_at is None or read_at < last):
        return WakeReason.AWAITING_READ
    if targets_so_far >= FANOUT_CAP:
        return WakeReason.FANOUT_CAP
    return None
