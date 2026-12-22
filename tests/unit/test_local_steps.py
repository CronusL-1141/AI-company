"""Days and hours of a wall clock as steps of a time axis (aiteam.local_steps).

Expected boundaries come from the zone rules themselves (``zoneinfo`` and ``datetime``),
a second source beside the module's own arithmetic. Named zones (tests/zone_clocks.py) put
the awkward clocks on every machine; the last test asks this machine's own.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from zone_clocks import at, clock_of

from aiteam.local_steps import LocalClock
from aiteam.types import DayRange
from aiteam.types import UsageSeriesGrain as Grain


@pytest.mark.parametrize(("zone", "day", "hours"), [
    ("America/Los_Angeles", date(2026, 3, 8), 23),
    ("America/Los_Angeles", date(2026, 11, 1), 25),
    ("Europe/Berlin", date(2026, 3, 29), 23),
    ("Australia/Lord_Howe", date(2026, 4, 5), 24.5),
    ("Asia/Kathmandu", date(2026, 11, 1), 24),
])
def test_a_day_runs_from_local_midnight_to_the_next(zone, day, hours):
    axis = clock_of(zone).axis(Grain.DAY, 7, at(zone, day.year, day.month, day.day, 12) + 2 * 86400)
    step = next(step for step in axis.steps if step.label == day.isoformat())
    following = day + timedelta(days=1)
    assert step.start == at(zone, day.year, day.month, day.day)
    assert step.end == at(zone, following.year, following.month, following.day)
    assert (step.end - step.start) / 3600 == hours


def test_a_year_has_every_day_once_and_ends_today():
    zone = "America/Los_Angeles"
    axis = clock_of(zone).axis(Grain.DAY, 365, at(zone, 2026, 12, 16, 5, 55))
    assert [step.label for step in axis.steps] == [
        (date(2025, 12, 17) + timedelta(days=n)).isoformat() for n in range(365)
    ]
    assert all(step.end == after.start for step, after in zip(axis.steps, axis.steps[1:], strict=False))


def test_the_hour_the_clock_repeats_is_two_steps():
    zone = "America/Los_Angeles"
    axis = clock_of(zone).axis(Grain.HOUR, 24, at(zone, 2026, 11, 1, 12, 20))
    labels = [step.label for step in axis.steps]
    assert labels[-1] == "2026-11-01T12:00:00-08:00"
    assert [label for label in labels if "T01:" in label] == ["2026-11-01T01:00:00-07:00", "2026-11-01T01:00:00-08:00"]
    assert {step.end - step.start for step in axis.steps} == {3600}


def test_the_hour_the_clock_skips_is_no_step():
    zone = "America/Los_Angeles"
    axis = clock_of(zone).axis(Grain.HOUR, 24, at(zone, 2026, 3, 8, 12, 20))
    assert not [step.label for step in axis.steps if step.label.startswith("2026-03-08T02:")]
    assert all(step.end == after.start for step, after in zip(axis.steps, axis.steps[1:], strict=False))


@pytest.mark.parametrize(("zone", "day", "count", "first", "last"), [
    pytest.param("America/Los_Angeles", date(2026, 3, 8), 23, "T00:00:00-08:00", "T23:00:00-07:00", id="skips an hour"),
    pytest.param("America/Los_Angeles", date(2026, 11, 1), 25, "T00:00:00-07:00", "T23:00:00-08:00", id="repeats one"),
    pytest.param("America/Los_Angeles", date(2026, 6, 1), 24, "T00:00:00-07:00", "T23:00:00-07:00", id="no change"),
    pytest.param("America/Santiago", date(2026, 9, 6), 23, "T01:00:00-03:00", "T23:00:00-03:00", id="skips midnight"),
    pytest.param("Australia/Lord_Howe", date(2026, 4, 5), 25, "T00:00:00+11:00", "T23:00:00+10:30", id="half an hour"),
])
def test_the_hours_of_a_day_long_past_are_all_there(zone, day, count, first, last):
    axis = clock_of(zone).axis(Grain.HOUR, DayRange(day, day), at(zone, 2027, 2, 1, 12, 20))
    labels = [step.label for step in axis.steps]
    assert (len(labels), labels[0], labels[-1]) == (count, day.isoformat() + first, day.isoformat() + last)
    assert len(set(labels)) == count
    # From one midnight to the next without a gap
    following = day + timedelta(days=1)
    assert all(step.end == after.start for step, after in zip(axis.steps, axis.steps[1:], strict=False))
    assert (axis.start, axis.end) == (clock_of(zone).axis(Grain.DAY, DayRange(day, day), at(zone, 2027, 2, 1)).start,
                                      at(zone, following.year, following.month, following.day))


def test_the_hours_of_today_end_with_the_current_one():
    zone, today = "America/Los_Angeles", date(2026, 12, 16)
    axis = clock_of(zone).axis(Grain.HOUR, DayRange(today - timedelta(days=1), today), at(zone, 2026, 12, 16, 5, 55))
    assert (len(axis.steps), axis.steps[-1].label) == (24 + 6, "2026-12-16T05:00:00-08:00")


def test_days_are_the_same_steps_counted_back_or_named():
    zone = "America/Los_Angeles"
    clock, now = clock_of(zone), at(zone, 2026, 12, 16, 5, 55)
    year = clock.axis(Grain.DAY, 365, now)
    assert clock.axis(Grain.DAY, DayRange(date(2025, 12, 17), date(2026, 12, 16)), now) == year
    around_a_change = clock.axis(Grain.DAY, DayRange(date(2026, 10, 30), date(2026, 11, 3)), now).steps
    assert around_a_change == tuple(step for step in year.steps if "2026-10-30" <= step.label <= "2026-11-03")


def test_hours_of_a_quarter_hour_zone_start_on_its_own_hours():
    axis = clock_of("Asia/Kathmandu").axis(Grain.HOUR, 24, at("Asia/Kathmandu", 2026, 11, 1, 12, 20))
    assert axis.steps[-1].label == "2026-11-01T12:00:00+05:45"
    assert axis.steps[-1].start % 3600 == 900


def test_this_machines_days_are_the_ones_its_own_clock_draws():
    now = int(datetime.now(tz=UTC).timestamp())
    for step in LocalClock().axis(Grain.DAY, 365, now).steps:
        day = datetime.fromisoformat(step.label)  # naive: this machine's wall clock
        assert (step.start, step.end) == (int(day.timestamp()), int((day + timedelta(days=1)).timestamp()))
