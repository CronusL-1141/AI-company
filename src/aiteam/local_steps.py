"""The days and hours of this machine's wall clock, as steps of a time axis.

Usage is stored by UTC quarter hour; a page shows local days and hours. Where one day
ends is asked of the system's zone rules, so the days the clock changes on are 23 or 25
hours long, and the hour it repeats is two steps.

Reads the clock's offset and nothing else. The grouping happens in SQL
(aiteam.storage.usage_series), from the same ``OffsetSpan`` list and keys.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from itertools import pairwise
from typing import NamedTuple

from aiteam.clock import from_timestamp
from aiteam.types import UsageSeriesGrain

HOUR = 3600
DAY = 24 * HOUR
_EPOCH_DAY = date(1970, 1, 1).toordinal()


class OffsetSpan(NamedTuple):
    """From ``start`` (epoch second) until the next span, the clock is ``offset`` seconds east of UTC."""

    start: int
    offset: int


class Step(NamedTuple):
    """One local day or hour: the instants from ``start`` up to, not including, ``end``.

    ``key`` names it in SQL: a day's number since 1970-01-01, or an hour's start.
    """

    key: int
    start: int
    end: int
    label: str


@dataclass(frozen=True)
class StepAxis:
    """Consecutive steps, oldest first, and the clock offsets in force over them."""

    grain: UsageSeriesGrain
    spans: tuple[OffsetSpan, ...]
    steps: tuple[Step, ...]

    @property
    def start(self) -> int:
        return self.steps[0].start

    @property
    def end(self) -> int:
        return self.steps[-1].end


def system_offset(at: int) -> int:
    """Seconds east of UTC this machine's clock shows at an instant."""
    return time.localtime(at).tm_gmtoff


class LocalClock:
    """A wall clock, given by its offset from UTC at any instant (default: this machine's)."""

    def __init__(self, offset_at: Callable[[int], int] = system_offset) -> None:
        self.offset_at = offset_at

    def day(self, at: int) -> str:
        """The local date of an instant, ``YYYY-MM-DD``."""
        return _day_label((at + self.offset_at(at)) // DAY)

    def moment(self, at: int) -> str:
        """An instant as local ISO 8601 with its offset."""
        return from_timestamp(at).astimezone(timezone(timedelta(seconds=self.offset_at(at)))).isoformat()

    def axis(self, grain: UsageSeriesGrain, span: int, now: int) -> StepAxis:
        """The last ``span`` local days or hours; the one ``now`` is in comes last."""
        if grain is UsageSeriesGrain.DAY:
            return self._days(span, now)
        return self._hours(span, now)

    def _days(self, span: int, now: int) -> StepAxis:
        today = (now + self.offset_at(now)) // DAY
        # A day either side, so that the first and last midnight are inside.
        spans = self._spans(now - (span + 1) * DAY, now + 2 * DAY)
        numbers = range(today - span + 1, today + 1)
        midnights = [_midnight(number, spans) for number in (*numbers, today + 1)]
        return StepAxis(UsageSeriesGrain.DAY, spans, tuple(
            Step(number, start, end, _day_label(number))
            for number, (start, end) in zip(numbers, pairwise(midnights), strict=True)
        ))

    def _hours(self, span: int, now: int) -> StepAxis:
        # A repeated or cut hour takes a step of its own, so fewer than span hours may pass.
        spans = self._spans(now - (span + 1) * HOUR, now + HOUR)
        steps: list[Step] = []
        at = now
        while len(steps) < span:
            index = max(i for i, candidate in enumerate(spans) if candidate.start <= at)
            since, offset = spans[index]
            hour = at - (at + offset) % HOUR
            start = max(since, hour)
            end = min([hour + HOUR, *(later.start for later in spans[index + 1:index + 2])])
            steps.append(Step(start, start, end, self.moment(start)))
            at = start - 1
        return StepAxis(UsageSeriesGrain.HOUR, spans, tuple(reversed(steps)))

    def _spans(self, start: int, end: int) -> tuple[OffsetSpan, ...]:
        """The offsets in force from ``start`` to ``end``; a change is found to the second."""
        spans = [OffsetSpan(start, self.offset_at(start))]
        at = start
        while at < end:
            following = min(at + DAY, end)
            if self.offset_at(following) == spans[-1].offset:
                at = following
                continue
            before = at
            while following - before > 1:
                middle = (before + following) // 2
                if self.offset_at(middle) == spans[-1].offset:
                    before = middle
                else:
                    following = middle
            spans.append(OffsetSpan(following, self.offset_at(following)))
            at = following
        return tuple(spans)


def _day_label(number: int) -> str:
    return date.fromordinal(_EPOCH_DAY + number).isoformat()


def _midnight(number: int, spans: tuple[OffsetSpan, ...]) -> int:
    """The first instant of a local day (01:00, where the clock skips midnight itself)."""
    for span, following in pairwise(spans):
        start = max(span.start, number * DAY - span.offset)
        if start < following.start:
            return start
    return max(spans[-1].start, number * DAY - spans[-1].offset)
