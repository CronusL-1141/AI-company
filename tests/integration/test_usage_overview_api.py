"""One screen of the overview page in one answer: its usage, and what that costs.

Every case asks both routes, as the page does. The yardstick is the single series of
/api/usage/series and /api/pricing/usage-series: an overview is those of the year and of
the range, all read at one moment.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlalchemy.engine import make_url
from zone_clocks import at, clock_of

from aiteam.api import deps, series_query
from aiteam.api.routes import pricing_usage as pricing_routes
from aiteam.api.routes import usage as usage_routes
from aiteam.clock import from_timestamp
from aiteam.services import series_frame
from aiteam.storage.connection import get_engine

from ._usage_page import CC, CODEX, TODAY, Page, days_ago, local

USD = 10**12
USAGE, AMOUNTS = "/api/usage/overview", "/api/pricing/usage-overview"
SERIES = {USAGE: "/api/usage/series", AMOUNTS: "/api/pricing/usage-series"}
both_routes = pytest.mark.parametrize("path", [pytest.param(USAGE, id="usage"), pytest.param(AMOUNTS, id="amounts")])


def set_now(monkeypatch, moment: int) -> None:
    for module in (usage_routes, pricing_routes, series_query):
        monkeypatch.setattr(module, "utc_now", lambda: from_timestamp(moment))


@pytest.fixture
def page(integration_client, monkeypatch) -> Page:
    set_now(monkeypatch, local(TODAY, 12, 10))
    return Page(integration_client)


@pytest.fixture
def busy_page(page) -> Page:
    """Nine models of two hosts in nine projects over forty days, some unpriced, with sessions left open for days."""
    for back in range(40):
        filled_in = local(days_ago(min(back, 15)), 23)  # metered live for the last two weeks only
        for number in range(back % 4):
            page.used(local(days_ago(back), 7 + 5 * number, 20), harness=CC if number == 1 else CODEX,
                      model=f"m-{(back + number) % 9}", project=f"p-{(back - number) % 9}" if back % 5 else None,
                      requests=1 + back + number, layers=(back, 2 * back + number, None if number else 4, 7 * back),
                      amount=(back + 1) * USD + number, priced=back + number, written=filled_in)
    for back, hour, harness in ((1, 20, CODEX), (0, 8, CC), (0, 12, CODEX)):
        page.used(local(days_ago(back), hour), harness=harness, model="m-2", project="p-1", requests=6, amount=USD)
    for begun, ended in ((38, 30), (22, 11), (12, 12), (5, 0)):
        page.opened(local(days_ago(begun), 9), last=local(days_ago(ended), 10), role="leader")
    return page


def days(first: date, last: date) -> dict[str, str]:
    return {"first_day": first.isoformat(), "last_day": last.isoformat()}


def tally(buckets: list[dict]) -> dict[str, Counter]:
    """Group key -> each of its numbers over these steps; an unknown one adds nothing."""
    sums: dict[str, Counter] = {}
    for bucket in buckets:
        for key, value in bucket["values"].items():
            sums.setdefault(key, Counter()).update(
                {name: Decimal(number) for name, number in value.items() if number is not None})
    return sums


def whole(buckets: list[dict]) -> Counter:
    """The same over all groups, however they are split."""
    return sum(tally(buckets).values(), Counter())


def by_day(series: dict) -> dict[str, Counter]:
    """The days of a series that have usage, whether it is by the day or by the hour."""
    steps: dict[str, list[dict]] = {}
    for bucket in series["buckets"]:
        steps.setdefault(bucket["start"][:10], []).append(bucket)
    return {day: total for day, buckets in steps.items() if (total := whole(buckets))}


def assert_every_series_agrees(overview: dict) -> None:
    """The same time adds up to the same in each series: in both splits, folded or not, and in both stretches."""
    year, chosen = overview["year"], overview["range"]
    of_year, of_range = by_day(year["model"]), by_day(chosen["model"])
    assert by_day(year["project"]) == of_year
    assert by_day(chosen["project"]) == by_day(chosen["each_project"]) == of_range
    # The last 24 hours begin somewhere in a day; the others are whole.
    starts = [bucket["start"] for bucket in chosen["model"]["buckets"]]
    both = {start[:10] for start in starts if start[11:16] in ("", "00:00") and start[:10] >= year["first_day"]}
    assert {day: of_range.get(day) for day in both} == {day: of_year.get(day) for day in both}


# ---------------------------------------------------------------- one moment


@contextmanager
def written_between_reads(page: Page) -> Iterator[list[int]]:
    """Before each statement the service sends, one more row of usage with its amount is committed beside it."""
    engine = get_engine(deps.get_repository().db_url)
    page.used(local(TODAY, 11), requests=3, amount=USD, project="p-1")
    written: list[int] = []
    file = make_url(str(engine.url)).database
    with closing(sqlite3.connect(file, isolation_level=None, check_same_thread=False)) as beside:
        copies = []
        for table in ("usage_time_buckets", "pricing_usage_buckets"):
            columns = [name for _, name, *_ in beside.execute(f"PRAGMA table_info({table})") if name != "source_id"]
            copies.append(f"INSERT INTO {table} (source_id, {', '.join(columns)}) SELECT 'late-' || ?, "
                          f"{', '.join(columns)} FROM {table} WHERE source_id = 'source-{page.rows}'")

        def write(*_) -> None:
            written.append(len(written))
            for copy in copies:
                assert beside.execute(copy, (written[-1],)).rowcount == 1

        event.listen(engine.sync_engine, "before_cursor_execute", write)
        try:
            yield written
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", write)


@both_routes
@pytest.mark.parametrize("asked", [
    pytest.param(days(TODAY, TODAY), id="today, by the hour"),
    pytest.param({"range": "24h"}, id="the last 24 hours"),
    pytest.param({"range": "30d"}, id="30 days"),
    pytest.param(days(days_ago(500), TODAY), id="more than a year"),
])
def test_an_answer_is_one_moment_however_much_is_written_meanwhile(page, path, asked):
    # Given a ledger that grows with every statement the service reads it by
    page.used(local(days_ago(500), 9))
    with written_between_reads(page) as written:
        # When a screen is read
        overview = page.read(path=path, **asked)
        during = len(written)
        later = page.read(path=path, **asked)

    # Then all of it is of one moment, before the next one is
    assert during > 4
    assert_every_series_agrees(overview)
    count = "requests" if path == USAGE else "priced_requests"
    first, second = (whole(answer["year"]["model"]["buckets"])[count] for answer in (overview, later))
    assert 3 <= first < second


# ---------------------------------------------------------------- which steps


@both_routes
@pytest.mark.parametrize(("preset", "steps"), [
    ("24h", {"grain": "hour", "span": 24}), ("7d", {"span": 7}), ("30d", {"span": 30}), ("1y", {"span": 365}),
])
def test_an_overview_is_the_series_of_its_year_and_of_its_range(busy_page, path, preset, steps):
    for scope in ({}, {"harness": CC}, {"project_id": "p-1"}, {"origin": ""}):
        overview = busy_page.read(path=path, range=preset, **scope)
        for stretch, name, wanted in (
            ("year", "model", {}), ("year", "project", {}), ("range", "model", steps), ("range", "project", steps),
            ("range", "each_project", {**steps, "fold": False}),
        ):
            grouping = "model" if name == "model" else "project"
            alone = busy_page.read(path=SERIES[path], group_by=grouping, **wanted, **scope)
            for series in (overview[stretch][name], alone):  # models with as many requests come in any order
                series.get("unpriced", []).sort(key=lambda left_out: (-left_out["requests"], left_out["key"]))
            assert overview[stretch][name] == alone
        assert whole(overview["range"]["model"]["buckets"])
        assert_every_series_agrees(overview)


@both_routes
def test_an_overview_names_the_days_it_covers(page, path):
    page.used(local(days_ago(41), 9))
    for asked, since in (({}, 29), ({"range": "24h"}, 1), ({"range": "7d"}, 6), ({"range": "30d"}, 29),
                         ({"range": "1y"}, 364), ({"range": "all"}, 41)):
        overview = page.read(path=path, **asked)
        for stretch, first in (("year", 364), ("range", since)):
            assert (overview[stretch]["first_day"], overview[stretch]["last_day"]) == (
                days_ago(first).isoformat(), TODAY.isoformat())
            starts = [step["start"][:10] for step in overview[stretch]["model"]["buckets"]]
            assert (starts[0], starts[-1]) == (days_ago(first).isoformat(), TODAY.isoformat())


@both_routes
@pytest.mark.parametrize(("since", "until"), [
    pytest.param(14, 12, id="three days, a session still open after them"),
    pytest.param(29, 9, id="weeks of the past"),
    pytest.param(3, 0, id="up to today"),
    pytest.param(60, 35, id="from before the first record"),
])
def test_chosen_days_are_those_of_the_year(busy_page, path, since, until):
    for scope in ({}, {"harness": CODEX}, {"origin": ""}):
        overview = busy_page.read(path=path, **days(days_ago(since), days_ago(until)), **scope)
        for name in ("model", "project"):
            chosen = overview["range"][name]["buckets"]
            assert chosen == overview["year"][name]["buckets"][364 - since:365 - until]
            assert len(chosen) == since - until + 1 and tally(chosen)
        assert_every_series_agrees(overview)


@both_routes
@pytest.mark.parametrize("back", [0, 13, 38, 60], ids=["today", "metered live", "filled in", "before any record"])
def test_a_single_day_is_by_the_hour(busy_page, path, back):
    day = days_ago(back)
    overview = busy_page.read(path=path, **days(day, day))
    hours = overview["range"]["model"]["buckets"]
    assert [hour["start"][:13] for hour in hours] == [f"{day}T{hour:02}" for hour in range(24)]
    assert_every_series_agrees(overview)


@both_routes
def test_days_older_than_the_year_are_there_too(page, path):
    # Given usage 500 and 400 days ago, and today
    for back, requests in ((500, 3), (400, 7), (0, 5)):
        page.used(local(days_ago(back), 9), requests=requests, amount=requests * USD, project=f"p-{back}")
    count = "requests" if path == USAGE else "priced_requests"

    def counted(**asked) -> dict[str, int]:
        overview = page.read(path=path, **asked)
        assert_every_series_agrees(overview)
        assert whole(overview["year"]["model"]["buckets"])[count] == 5
        return {day: total[count] for day, total in by_day(overview["range"]["model"]).items()}

    # Then a range reaches as far back as it says, by day or by hour, and all of it to the first record
    old, older, today = (days_ago(back).isoformat() for back in (400, 500, 0))
    assert counted(**days(days_ago(410), days_ago(390))) == {old: 7}
    assert counted(**days(days_ago(400), days_ago(400))) == {old: 7}
    assert counted(range="all") == {older: 3, old: 7, today: 5}
    everything = page.read(path=path, range="all")["range"]["model"]["buckets"]
    assert [step["start"] for step in everything] == [days_ago(back).isoformat() for back in range(500, -1, -1)]


@both_routes
def test_all_of_an_empty_ledger_is_today(page, path):
    overview = page.read(path=path, range="all")
    assert (overview["range"]["first_day"], overview["range"]["last_day"]) == (TODAY.isoformat(), TODAY.isoformat())
    assert all(not step["values"] for step in overview["range"]["model"]["buckets"])


def test_a_group_keeps_its_colour_in_every_range(busy_page):
    # Given nine models and nine projects, of which seven each have a colour
    year = busy_page.read(path=USAGE)["year"]
    colours = {name: {group["key"]: group["color"] for group in year[name]["groups"]} for name in ("model", "project")}
    for shown in colours.values():
        assert sorted(filter(None, shown.values())) == list(range(1, 8)) and "other" in shown

    # When days are read in which those without one are all, or among the most used
    for back in range(1, 40):
        chosen = busy_page.read(path=USAGE, **days(days_ago(back), days_ago(back)))["range"]
        # Then each is shown there as in the year, and every project has its own row besides
        for name, shown in colours.items():
            assert all(group["color"] == shown[group["key"]] for group in chosen[name]["groups"])
        alone = {group["key"]: group["color"] for group in chosen["each_project"]["groups"]}
        assert "other" not in alone
        assert all(color == colours["project"].get(key) for key, color in alone.items())


def test_reading_the_amounts_has_the_prices_of_models_without_one_looked_for(page, monkeypatch):
    # Given models of both hosts without a price, one of them used in an old range only
    asked = []

    def request(choice, models, *, now, claude_models=()):
        asked.append((set(models), set(claude_models)))

    monkeypatch.setattr(pricing_routes.pricing_refresh, "request_refresh", request)
    page.used(local(days_ago(400), 9), model="gone")
    page.used(local(TODAY, 9), model="new")
    page.used(local(TODAY, 9), model="new-too", harness=CC)
    page.used(local(TODAY, 9), model="priced", amount=USD)

    # When a screen that shows them is read
    page.read(path=AMOUNTS, **days(days_ago(400), days_ago(400)))

    # Then the check is asked for them all
    assert asked == [({"gone", "new"}, {"new-too"})]


# ---------------------------------------------------------------- what a step without a number means


def test_an_hour_still_to_come_is_no_hour_without_usage(page):
    # Given a service at 12:10, with usage since 09:00 today and none at 10:00
    page.used(local(TODAY, 9), requests=2)
    page.used(local(TODAY, 12, 5), requests=4)

    # When today is read by the hour
    hours = page.read(path=USAGE, **days(TODAY, TODAY))["range"]["model"]["buckets"]

    # Then each hour says which it is: before the first record, metered, metered without usage, or to come
    assert [hour["state"] for hour in hours] == ["no_record"] * 9 + ["measured"] * 4 + ["upcoming"] * 11
    assert [index for index, hour in enumerate(hours) if hour["values"]] == [9, 12]
    assert not any(hour["complete"] or hour["active"] or hour["unmeasured"] for hour in hours[13:])

    # And the last 24 hours end with the current one
    last = page.read(path=USAGE, range="24h")["range"]["model"]["buckets"]
    assert last[-1] == hours[12] and "upcoming" not in {hour["state"] for hour in last}


def test_a_session_open_beyond_the_range_was_not_last_active_in_it(page):
    # Given a session from ten days ago to yesterday, all of it metered
    page.used(local(days_ago(20), 9), harness=CC)
    page.opened(local(days_ago(10), 9), last=local(days_ago(1), 9), role="leader")

    # When days between are read, and one of them by the hour
    between = page.read(path=USAGE, **days(days_ago(8), days_ago(5)))["range"]["model"]["buckets"]
    hours = page.read(path=USAGE, **days(days_ago(5), days_ago(5)))["range"]["model"]["buckets"]

    # Then nothing says it worked in the last of them
    assert [(step["state"], step["active"], step["unmeasured"]) for step in between] == [("measured", False, {})] * 4
    assert {(step["state"], step["active"]) for step in hours} == {("measured", False)}


# ---------------------------------------------------------------- the clock


ZONE = "America/Los_Angeles"


@both_routes
@pytest.mark.parametrize("still_open", [True, False], ids=["that day itself", "looking back"])
@pytest.mark.parametrize(("day", "count", "ones"), [
    pytest.param(date(2026, 3, 8), 23, ["T01:00:00-08:00", "T03:00:00-07:00"], id="an hour skipped"),
    pytest.param(date(2026, 11, 1), 25, ["T01:00:00-07:00", "T01:00:00-08:00"], id="an hour repeated"),
    pytest.param(date(2026, 6, 1), 24, ["T01:00:00-07:00", "T02:00:00-07:00"], id="no change"),
])
def test_a_day_has_the_hours_its_clock_shows(page, monkeypatch, path, day, count, ones, still_open):
    # Given a service in that zone at 12:10 of the day or two days on, and a number of its own in every
    # quarter hour from 23:00 the day before to then, or to 01:00 the day after
    for module in (series_frame, series_query):
        monkeypatch.setattr(module, "LocalClock", lambda: clock_of(ZONE))
    start, noon = at(ZONE, day.year, day.month, day.day), at(ZONE, day.year, day.month, day.day, 12)
    set_now(monkeypatch, noon + 600 + (0 if still_open else 2 * 86400))
    used = range(start - 3600, noon + 900 if still_open else start + (count + 1) * 3600, 900)
    numbers = {instant: place for place, instant in enumerate(used, 1)}
    for instant, requests in numbers.items():
        page.used(instant, requests=requests, amount=requests * USD)

    # When the day is read
    overview = page.read(path=path, **days(day, day))
    hours = overview["range"]["model"]["buckets"]

    # Then it has each hour there is in it once, with exactly the quarters from its start on
    around = [hour["start"].removeprefix(day.isoformat()) for hour in hours][1:3]
    assert around == ones and len({hour["start"] for hour in hours}) == len(hours) == count
    number = "requests" if path == USAGE else "amount_usd"
    assert [Decimal(whole([hour])[number]) for hour in hours] == [
        sum(numbers.get(start + (4 * hour + quarter) * 900, 0) for quarter in range(4)) for hour in range(count)]
    if path == USAGE:
        passed = (noon - start) // 3600 + 1 if still_open else count
        assert [hour["state"] for hour in hours] == ["measured"] * passed + ["upcoming"] * (count - passed)

    # And their sum is what the year has for the day
    (whole_day,) = [step for step in overview["year"]["model"]["buckets"] if step["start"] == day.isoformat()]
    assert whole([whole_day]) == whole(hours)


# ---------------------------------------------------------------- what is refused


@both_routes
@pytest.mark.parametrize(("asked", "reason"), [
    pytest.param(days(TODAY, days_ago(1)), f"first_day（{TODAY}）晚于 last_day（{days_ago(1)}）", id="backwards"),
    pytest.param({"first_day": TODAY.isoformat()}, "要成对给", id="no end"),
    pytest.param({"last_day": TODAY.isoformat()}, "要成对给", id="no start"),
    pytest.param({**days(TODAY, TODAY), "range": "30d"}, "二选一", id="with a named range, the default one too"),
    pytest.param(days(TODAY, TODAY + timedelta(days=1)), f"今天是 {TODAY}", id="not come yet"),
    pytest.param(days(date(206, 12, 1), TODAY), "2020-01-01", id="a year mistyped"),
])
def test_a_range_without_an_answer_is_refused_with_the_reason(page, path, asked, reason):
    assert reason in page.read(400, path=path, **asked)["detail"]


@both_routes
@pytest.mark.parametrize("asked", [{"range": "2w"}, {"first_day": "2026-13-01", "last_day": TODAY.isoformat()}],
                         ids=["no such range", "no such day"])
def test_what_names_no_range_is_refused(page, path, asked):
    page.read(422, path=path, **asked)
