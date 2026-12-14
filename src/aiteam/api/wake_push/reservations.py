"""Reserve a delivery under the decision lock, then run its work outside that lock."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiteam.api.wake_push.transport import Target, Transport
    from aiteam.storage.wake_push import WakePushStore
    from aiteam.types import WakeDelivery


@dataclass(frozen=True)
class Reservation:
    row_ids: list[str]
    # A merge inherits the original write. Only the host can have additional work.
    after_merge: Callable[[Transport], Awaitable[None]] | None = None
    default_route: str = ""


class Reservations:
    """By default a host sends the newly reserved rows in one submission."""

    async def reserve(self, store: WakePushStore, target: Target, rows: list[WakeDelivery]) -> Reservation:
        return Reservation([row.id for row in rows if await store.record(row)])
