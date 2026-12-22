"""Usage and what it costs over chosen days: ``first_day`` and ``last_day`` of both series.

Every case asks both routes, as the page does. What the fixed lengths answer is the
yardstick: a range is the same steps, cut elsewhere.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

import pytest
from zone_clocks import at, clock_of

from aiteam.api import series_query
from aiteam.api.routes import pricing_usage as pricing_routes
from aiteam.api.routes import usage as usage_routes
from aiteam.clock import from_timestamp
from aiteam.services import series_frame

from ._usage_page import CC, CODEX, TODAY, Page, days_ago, local

USD = 10**12
USAGE, AMOUNTS = "/api/usage/series", "/api/pricing/usage-series"
both_series = pytest.mark.parametrize("path", [pytest.param(USAGE, id="usage"), pytest.param(AMOUNTS, id="amounts")])


def set_now(monkeypatch, moment: int) -> None:
    for module in (usage_routes, pricing_routes, series_query):
        monkeypatch.setattr(module, "utc_now", lambda: from_timestamp(moment))


@pytest.fixture
def page(integration_client, monkeypatch) -> Page:
    set_now(monkeypatch, local(TODAY, 12, 10))
    return Page(integration_client)


@pytest.fixture
def busy_page(page) -> Page:
    """Nine models of two hosts in two projects over forty days, some unpriced, with sessions left open for days."""
    for back in range(40):
        filled_in = local(days_ago(min(back, 15)), 23)  # metered live for the last two weeks only
        for number in range(back % 4):
            page.used(local(days_ago(back), 7 + 5 * number, 20), harness=CC if number == 1 else CODEX,
                      model=f"m-{(back + number) % 9}", project="p-1" if back % 3 else None,
                      requests=1 + back + number, layers=(back, 2 * back + number, None if number else 4, 7 * back),
                      amount=(back + 1) * USD + number, priced=back + number, written=filled_in)
    for begun, ended in ((38, 30), (22, 11), (12, 12), (5, 0)):
        page.opened(local(days_ago(begun), 9), last=local(days_ago(ended), 10), role="leader")
    return page


def over(first: date, last: date) -> dict[str, str]:
    return {"first_day": first.isoformat(), "last_day": last.isoformat()}


def tally(buckets: list[dict]) -> dict[str, Counter]:
    """Group key -> each of its numbers over these steps; an unknown one adds nothing."""
    sums: dict[str, Counter] = {}
    for bucket in buckets:
        for key, value in bucket["values"].items():
            sums.setdefault(key, Counter()).update(
                {name: Decimal(number) for name, number in value.items() if number is not None})
    return sums


RANGES = [
    pytest.param(14, 14, id="one day"),
    pytest.param(14, 12, id="three days, a session still open after them"),
    pytest.param(29, 9, id="weeks of the past"),
    pytest.param(3, 0, id="up to today"),
    pytest.param(60, 35, id="from before the first record"),
]


@both_series
@pytest.mark.parametrize(("since", "until"), RANGES)
def test_a_range_is_those_days_of_the_year(busy_page, path, since, until):
    # Given the year's answer, and the days asked for in it
    wanted = over(days_ago(since), days_ago(until))
    for asked in ({}, {"group_by": "project"}, {"harness": CC}, {"project_id": "p-1", "fold": False}):
        year = busy_page.read(path=path, grain="day", span=365, **asked)["buckets"]
        expected = [step for step in year if wanted["first_day"] <= step["start"] <= wanted["last_day"]]

        # When only they are read
        days = busy_page.read(path=path, grain="day", **wanted, **asked)["buckets"]

        # Then they add up to the same, and say the same of each day: what is missing in it, too
        assert len(days) == since - until + 1
        assert tally(days) == tally(expected) and tally(days)
        assert days == expected


@both_series
def test_the_hours_of_a_range_add_up_to_its_days(busy_page, path):
    for since, until in ((38, 36), (13, 13), (7, 6), (1, 0)):
        asked = over(days_ago(since), days_ago(until))
        hours = busy_page.read(path=path, grain="hour", **asked)["buckets"]
        assert tally(hours) == tally(busy_page.read(path=path, grain="day", **asked)["buckets"]) != {}
        assert {hour["start"][:10] for hour in hours} == {
            days_ago(back).isoformat() for back in range(until, since + 1)}


@both_series
def test_the_same_days_named_or_counted_back_are_one_answer(busy_page, path):
    for span in (7, 30, 365):
        named = busy_page.read(path=path, grain="day", **over(days_ago(span - 1), TODAY))
        assert named == busy_page.read(path=path, grain="day", span=span)


def test_a_session_open_beyond_the_range_was_not_last_active_in_it(page):
    # Given a session from ten days ago to yesterday, all of it metered
    page.used(local(days_ago(20), 9), harness=CC)
    page.opened(local(days_ago(10), 9), last=local(days_ago(1), 9), role="leader")

    # When days between are read
    days = page.read(grain="day", **over(days_ago(8), days_ago(5)))["buckets"]

    # Then nothing says it worked in the last of them
    assert [(day["state"], day["active"], day["unmeasured"]) for day in days] == [("measured", False, {})] * 4


def test_everything_on_record_can_be_more_than_a_year(page):
    # Given usage from 500 days ago on, and a machine's record that starts with it
    page.used(local(days_ago(500), 9), requests=3, amount=USD)
    page.used(local(TODAY, 9), requests=5, amount=2 * USD)
    recorded_from = date.fromisoformat(page.read(grain="day", span=365)["recorded_from"])
    assert recorded_from == days_ago(500)

    # When all of it is read
    usage, amounts = (page.read(path=path, grain="day", **over(recorded_from, TODAY)) for path in (USAGE, AMOUNTS))

    # Then every day is there once, and both ends count
    assert [step["start"] for step in usage["buckets"]] == [days_ago(back).isoformat() for back in range(500, -1, -1)]
    assert [step["start"] for step in amounts["buckets"]] == [step["start"] for step in usage["buckets"]]
    assert usage["span"] == 501
    assert {step["state"] for step in usage["buckets"]} == {"measured"}
    assert tally(usage["buckets"])["codex:m-1"]["requests"] == 8
    assert tally(amounts["buckets"])["codex:m-1"]["amount_usd"] == 3


def test_a_group_keeps_its_colour_and_its_place_in_every_range(busy_page):
    # Given nine models, of which seven have a colour
    colours = {group["key"]: group["color"] for group in busy_page.read(grain="day", span=365)["groups"]}
    assert sorted(place for place in colours.values() if place) == list(range(1, 8)) and "other" in colours

    # When days are read in which the models without one are all, or among the most used
    seen = [busy_page.read(grain="day", **over(days_ago(back), days_ago(back)))["groups"] for back in range(1, 40)]

    # Then each model is shown there as in the year
    assert {group["key"] for groups in seen for group in groups} == set(colours)
    assert all(group["color"] == colours[group["key"]] for groups in seen for group in groups)


# ---------------------------------------------------------------- the clock


ZONE = "America/Los_Angeles"


@both_series
@pytest.mark.parametrize(("day", "count", "ones"), [
    pytest.param(date(2026, 3, 8), 23, ["T01:00:00-08:00", "T03:00:00-07:00"], id="an hour skipped"),
    pytest.param(date(2026, 11, 1), 25, ["T01:00:00-07:00", "T01:00:00-08:00"], id="an hour repeated"),
])
def test_a_day_the_clock_changes_has_each_of_its_hours_once(page, monkeypatch, path, day, count, ones):
    # Given a service in that zone, and a number of its own in every quarter hour from 23:00 the day before
    # to 01:00 the day after
    for module in (series_frame, series_query):
        monkeypatch.setattr(module, "LocalClock", lambda: clock_of(ZONE))
    start = at(ZONE, day.year, day.month, day.day)
    quarters = range(start - 3600, start + (count + 1) * 3600, 900)
    used = {instant: place for place, instant in enumerate(quarters, 1)}
    for instant, requests in used.items():
        page.used(instant, requests=requests, amount=requests * USD)

    # When the day is read by the hour
    hours = page.read(path=path, grain="hour", **over(day, day))["buckets"]

    # Then each hour that passed has exactly the four quarters from its start on
    number = "requests" if path == USAGE else "amount_usd"
    assert [Decimal(hour["values"]["codex:m-1"][number]) for hour in hours] == [
        sum(used[start + (4 * hour + quarter) * 900] for quarter in range(4)) for hour in range(count)]
    around = [hour["start"].removeprefix(day.isoformat()) for hour in hours][1:3]
    assert around == ones and len({hour["start"] for hour in hours}) == count

    # And the day is their sum
    (whole,) = page.read(path=path, grain="day", **over(day, day))["buckets"]
    assert tally([whole]) == tally(hours)


def test_today_by_the_hour_ends_with_the_current_one(page):
    page.used(local(TODAY, 12, 5), requests=4)
    hours = page.read(grain="hour", **over(TODAY, TODAY))
    assert hours["buckets"][-1]["values"]["codex:m-1"]["requests"] == 4
    assert hours["buckets"] == page.read(grain="hour", span=24)["buckets"][-hours["span"]:]


def test_days_before_the_first_record_are_unknown(page):
    page.used(local(days_ago(3), 9))
    days = page.read(grain="day", **over(days_ago(5), days_ago(2)))
    assert [day["state"] for day in days["buckets"]] == ["no_record", "no_record", "measured", "measured"]
    # A range entirely before it is an answer too
    hours = page.read(grain="hour", **over(days_ago(9), days_ago(9)))
    assert {hour["state"] for hour in hours["buckets"]} == {"no_record"} and hours["groups"] == []


# ---------------------------------------------------------------- what is refused


@both_series
@pytest.mark.parametrize(("asked", "reason"), [
    pytest.param({**over(TODAY, days_ago(1))}, f"first_day（{TODAY}）晚于 last_day（{days_ago(1)}）", id="backwards"),
    pytest.param({"first_day": TODAY.isoformat()}, "要成对给", id="no end"),
    pytest.param({"last_day": TODAY.isoformat()}, "要成对给", id="no start"),
    pytest.param({**over(TODAY, TODAY), "span": 365}, "span", id="with a length, the default one too"),
    pytest.param({**over(days_ago(3), TODAY), "grain": "hour"}, "最多 3 天，这一段有 4 天", id="too long by the hour"),
    pytest.param({**over(TODAY, TODAY + timedelta(days=1))}, f"今天是 {TODAY}", id="not come yet"),
    pytest.param({**over(date(206, 12, 1), TODAY)}, "2020-01-01", id="a year mistyped"),
])
def test_a_range_without_an_answer_is_refused_with_the_reason(page, path, asked, reason):
    assert reason in page.read(400, path=path, **asked)["detail"]


@both_series
def test_what_is_no_date_is_refused(page, path):
    page.read(422, path=path, first_day="2026-13-01", last_day=TODAY.isoformat())
