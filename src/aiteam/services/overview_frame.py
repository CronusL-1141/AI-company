"""One screen of usage over time: the days it covers, and the series it is made of.

An overview is the last year by day and the range a reader chose, each split by model and
by project (docs/usage-overview-design.md §5). Usage (aiteam.services.usage_series) and what
it costs (aiteam.services.pricing_usage_series) are an answer each. Both read an axis of
steps once, whatever is made of it: every series here is a stretch of one, so the same day
is the same in all of them, and the range costs next to nothing where it is days of the year.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from aiteam.local_steps import LocalClock, StepAxis
from aiteam.services.series_frame import YEAR_DAYS, Ledger
from aiteam.types import (
    DayRange,
    OverviewDays,
    OverviewQuery,
    OverviewRange,
    RangePreset,
    Series,
    UsageOverview,
    UsageSeriesGrain,
    UsageSeriesGrouping,
)

# Both ways an overview is split, in the order the store returns a row's groups.
SPLITS = (UsageSeriesGrouping.MODEL, UsageSeriesGrouping.PROJECT)
_DAYS = {RangePreset.LAST_7_DAYS: 7, RangePreset.LAST_30_DAYS: 30, RangePreset.LAST_YEAR: YEAR_DAYS}
_HOURS = 24


@dataclass(frozen=True)
class Stretch:
    """Consecutive steps of an axis, and the days they are of."""

    days: DayRange
    axis: StepAxis
    steps: range


# What a service makes of the axes it has read: the series of a stretch in one grouping, folded or not.
SeriesOf = Callable[[Stretch, UsageSeriesGrouping, bool], Series]


@dataclass(frozen=True)
class OverviewFrame:
    """The stretches an overview is made of. The range is by day, or by hour on an axis of its own."""

    year: Stretch
    range: Stretch

    @property
    def axes(self) -> list[StepAxis]:
        """What there is to read, each axis once."""
        return [self.year.axis] if self.range.axis is self.year.axis else [self.year.axis, self.range.axis]


def overview_frame(ledger: Ledger, query: OverviewQuery, recorded_from: int | None) -> OverviewFrame:
    clock, now = ledger.clock, ledger.now
    year, hours = clock.last_days(YEAR_DAYS, now), None
    if query.range is RangePreset.LAST_24_HOURS:
        hours = clock.axis(UsageSeriesGrain.HOUR, _HOURS, now)
        chosen = DayRange(clock.date_at(hours.start), year.last)
    else:
        chosen = _chosen_days(clock, query.range, now, recorded_from)
        if chosen.days == 1:
            hours = clock.axis_of(chosen, UsageSeriesGrain.HOUR)
    first = year.first if hours else min(year.first, chosen.first)
    days = clock.axis_of(DayRange(first, year.last), UsageSeriesGrain.DAY)

    def by_day(part: DayRange) -> Stretch:
        start = (part.first - first).days
        return Stretch(part, days, range(start, start + part.days))

    return OverviewFrame(by_day(year), Stretch(chosen, hours, range(len(hours.steps))) if hours else by_day(chosen))


def _chosen_days(clock: LocalClock, chosen: RangePreset | DayRange, now: int, recorded_from: int | None) -> DayRange:
    if isinstance(chosen, DayRange):
        return chosen
    if chosen is RangePreset.ALL:
        # A machine whose clock is ahead can have sent a first record that is still to come here.
        return DayRange(clock.date_at(now if recorded_from is None else min(recorded_from, now)), clock.date_at(now))
    return clock.last_days(_DAYS[chosen], now)


def overview(frame: OverviewFrame, series: SeriesOf[Series]) -> UsageOverview[Series]:
    """The series of both stretches."""
    def split(stretch: Stretch) -> dict[str, str | Series]:
        return {"first_day": stretch.days.first.isoformat(), "last_day": stretch.days.last.isoformat(),
                **{grouping.value: series(stretch, grouping, True) for grouping in SPLITS}}

    each_project = series(frame.range, UsageSeriesGrouping.PROJECT, False)
    return UsageOverview(year=OverviewDays(**split(frame.year)),
                         range=OverviewRange(**split(frame.range), each_project=each_project))
