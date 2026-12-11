"""Whether a chosen target is pushed now: merging and the budget (design sections 6.1, 6.2).

For a target session S and channel C, in this order:

* ``thread_pending`` (Codex only, first): a push written to the thread has seen no
  turn of it since, on any channel (a queued input waits for the user's next one: at
  most one in flight);
* ``awaiting_read``: S was attempted on C less than MERGE_MINUTES ago and has not
  read C since (channel_read, channel_wait or channel_read_ack completed);
* ``wait_in_flight``: S has a channel_wait on C that has not reached its deadline;
* ``attempt_cap``: S had BUDGET_ATTEMPTS attempts in the last BUDGET_WINDOW_MINUTES,
  every channel counted;
* ``fanout_cap``: the message already has FANOUT_CAP targets.

The entry runs this and the reservation under one process lock, so two messages
never pass the same limit together. Whether anything is left unread
(``already_read``) is the entry's to ask, as it needs the count for the template.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from aiteam.api.wake_push.transport import Target
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeReason

MERGE_MINUTES = 30
BUDGET_ATTEMPTS = 6
BUDGET_WINDOW_MINUTES = 10
FANOUT_CAP = 4
# A channel_wait in flight lasts timeout_seconds + 4 x io_timeout_seconds + 5 from its
# start; with arguments missing or out of channel_wait's own ranges, this long.
WAIT_FALLBACK_MINUTES = 10
WAIT_TIMEOUT_MAX_SECONDS = 7200
WAIT_IO_MAX_SECONDS = 60
WAIT_DEFAULT_TIMEOUT_SECONDS = 45
WAIT_DEFAULT_IO_SECONDS = 10
WAIT_MARGIN_SECONDS = 5


def wait_deadline(arguments: dict | None, started: datetime) -> datetime:
    """When a channel_wait started at ``started`` with these arguments is over at the latest."""
    if arguments is None:
        return started + timedelta(minutes=WAIT_FALLBACK_MINUTES)
    timeout = arguments.get("timeout_seconds", WAIT_DEFAULT_TIMEOUT_SECONDS)
    io_timeout = arguments.get("io_timeout_seconds", WAIT_DEFAULT_IO_SECONDS)
    numbers = all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (timeout, io_timeout))
    if not numbers or not (0 < timeout <= WAIT_TIMEOUT_MAX_SECONDS and 0 < io_timeout <= WAIT_IO_MAX_SECONDS):
        return started + timedelta(minutes=WAIT_FALLBACK_MINUTES)
    return started + timedelta(seconds=timeout + 4 * io_timeout + WAIT_MARGIN_SECONDS)


async def held_back(store: WakePushStore, target: Target, channel: str, now: datetime, *,
                    targets_so_far: int) -> WakeReason | None:
    """Why the target is not pushed for this message now, or None."""
    session_id = target.session_id
    if target.harness == HarnessId.CODEX and await store.unturned_write(session_id):
        return WakeReason.THREAD_PENDING
    binding = await store.binding(target.project_id, channel, session_id)
    last = await store.last_attempt(session_id, target.project_id, channel)
    read_at = binding.read_at if binding is not None else None
    if last is not None and last > now - timedelta(minutes=MERGE_MINUTES) and (read_at is None or read_at < last):
        return WakeReason.AWAITING_READ
    if binding is not None and binding.wait_until is not None and binding.wait_until > now:
        return WakeReason.WAIT_IN_FLIGHT
    if await store.attempts_since(session_id, now - timedelta(minutes=BUDGET_WINDOW_MINUTES)) >= BUDGET_ATTEMPTS:
        return WakeReason.ATTEMPT_CAP
    if targets_so_far >= FANOUT_CAP:
        return WakeReason.FANOUT_CAP
    return None
