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
from aiteam.types import DayRange, UsageSeriesGrain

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

    def date_at(self, at: int) -> date:
        """The local date of an instant."""
        return _date((at + self.offset_at(at)) // DAY)

    def day(self, at: int) -> str:
        """The local date of an instant, ``YYYY-MM-DD``."""
        return self.date_at(at).isoformat()

    def moment(self, at: int) -> str:
        """An instant as local ISO 8601 with its offset."""
        return from_timestamp(at).astimezone(timezone(timedelta(seconds=self.offset_at(at)))).isoformat()

    def axis(self, grain: UsageSeriesGrain, span: int, now: int) -> StepAxis:
        """The last ``span`` local days or hours, the one ``now`` is in included."""
        if grain is UsageSeriesGrain.DAY:
            return self.axis_of(self.last_days(span, now), grain)
        # A repeated or cut hour takes a step of its own, so fewer than span hours may pass.
        # The walk goes back an hour more, to a step that starts inside its hour and is left out.
        spans = self._spans(now - (span + 1) * HOUR, now + HOUR)
        return StepAxis(grain, spans, self._hours(spans, spans[0].start, now)[-span:])

    def last_days(self, count: int, now: int) -> DayRange:
        """The last ``count`` local days, the one ``now`` is in included."""
        today = self.date_at(now)
        return DayRange(today - timedelta(days=count - 1), today)

    def axis_of(self, days: DayRange, grain: UsageSeriesGrain) -> StepAxis:
        """These days, or every hour there is in them, whether it has come or not."""
        first, last = (day.toordinal() - _EPOCH_DAY for day in (days.first, days.last))
        # A day either side, so that the first and last midnight are inside.
        spans = self._spans((first - 1) * DAY, (last + 2) * DAY)
        if grain is UsageSeriesGrain.HOUR:
            return StepAxis(grain, spans, self._hours(spans, _midnight(first, spans), _midnight(last + 1, spans) - 1))
        midnights = [_midnight(number, spans) for number in range(first, last + 2)]
        return StepAxis(grain, spans, tuple(
            Step(number, start, end, _date(number).isoformat())
            for number, (start, end) in enumerate(pairwise(midnights), first)
        ))

    def _hours(self, spans: tuple[OffsetSpan, ...], first: int, last: int) -> tuple[Step, ...]:
        """The hours from the one ``first`` is in to the one ``last`` is in."""
        steps: list[Step] = []
        at = last
        while at >= first:
            index = max(i for i, candidate in enumerate(spans) if candidate.start <= at)
            since, offset = spans[index]
            hour = at - (at + offset) % HOUR
            start = max(since, hour)
            end = min([hour + HOUR, *(later.start for later in spans[index + 1:index + 2])])
            steps.append(Step(start, start, end, self.moment(start)))
            at = start - 1
        return tuple(reversed(steps))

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


def _date(number: int) -> date:
    return date.fromordinal(_EPOCH_DAY + number)


def _midnight(number: int, spans: tuple[OffsetSpan, ...]) -> int:
    """The first instant of a local day (01:00, where the clock skips midnight itself)."""
    for span, following in pairwise(spans):
        start = max(span.start, number * DAY - span.offset)
        if start < following.start:
            return start
    return max(spans[-1].start, number * DAY - spans[-1].offset)
