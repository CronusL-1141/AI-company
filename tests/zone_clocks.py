"""Wall clocks of named zones, so a test meets the awkward ones on every machine.

Their rules come from ``zoneinfo``, a second source beside aiteam.local_steps' own arithmetic.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from aiteam.local_steps import LocalClock


def zone_rules(zone: str) -> ZoneInfo:
    try:
        return ZoneInfo(zone)
    except ZoneInfoNotFoundError:  # Windows ships no zone database
        pytest.skip(f"no rules for {zone} on this machine")


def clock_of(zone: str) -> LocalClock:
    info = zone_rules(zone)
    return LocalClock(lambda at: int(datetime.fromtimestamp(at, info).utcoffset().total_seconds()))


def at(zone: str, *wall: int) -> int:
    """The instant the zone's clock shows that wall time, as an epoch second."""
    return int(datetime(*wall, tzinfo=zone_rules(zone)).timestamp())
