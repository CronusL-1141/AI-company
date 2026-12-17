"""Usage over time, as the overview page asks for it: GET /api/usage/series."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest

from aiteam.api.routes import usage as usage_routes
from aiteam.clock import from_timestamp
from aiteam.types import TOKEN_LAYERS

from ._usage_page import CC, CODEX, TODAY, Page, days_ago, local


@pytest.fixture
def page(integration_client, monkeypatch) -> Page:
    monkeypatch.setattr(usage_routes, "utc_now", lambda: from_timestamp(local(TODAY, 12, 10)))
    return Page(integration_client)


def test_a_day_holds_each_models_layers_and_replies(page):
    # Given two models used today, one of them twice
    page.used(local(TODAY, 9), model="m-1", layers=(100, 7, 0, 900), requests=2)
    page.used(local(TODAY, 11), model="m-1", layers=(50, 3, 0, 100), requests=1)
    page.used(local(TODAY, 11), harness=CC, model="m-2", layers=(4, 40, 600, 8000), requests=5)

    # When the year is read by day
    series = page.read(grain="day", span=365)

    # Then today holds each model's four layers and reply count, and nothing sums the layers
    assert len(series["buckets"]) == 365 and series["metric"] == "usage_sum"
    assert series["buckets"][-1] == {
        "start": TODAY.isoformat(), "state": "measured", "complete": True, "active": True, "unmeasured": {},
        "values": {
            "codex:m-1": {"input_tokens": 150, "output_tokens": 10, "cache_creation_tokens": 0,
                          "cache_read_tokens": 1000, "requests": 3},
            "claude-code:m-2": {"input_tokens": 4, "output_tokens": 40, "cache_creation_tokens": 600,
                                "cache_read_tokens": 8000, "requests": 5},
        },
    }
    assert {group["key"]: (group["label"], group["harness"]) for group in series["groups"]} == {
        "codex:m-1": ("m-1", CODEX), "claude-code:m-2": ("m-2", CC),
    }


def test_a_layer_nobody_measured_is_unknown_not_zero(page):
    page.used(local(TODAY, 9), layers=(10, 2, None, 5))
    page.used(local(TODAY, 10), layers=(10, 2, None, 5))
    value = page.days()[TODAY.isoformat()]["values"]["codex:m-1"]
    assert (value["output_tokens"], value["cache_creation_tokens"]) == (4, None)


def test_a_local_day_starts_at_local_midnight(page):
    page.used(local(TODAY) - 1, requests=3)
    page.used(local(TODAY), requests=5)
    days = page.days()
    assert days[days_ago(1).isoformat()]["values"]["codex:m-1"]["requests"] == 3
    assert days[TODAY.isoformat()]["values"]["codex:m-1"]["requests"] == 5


# ---------------------------------------------------------------- the local clock


def _clock_changes() -> list[tuple[date, int]]:
    """Days of the last year this machine's clock makes shorter or longer than 24 hours."""
    lengths = [(day, (local(day + timedelta(days=1)) - local(day)) // 3600) for day in map(days_ago, range(1, 366))]
    return [(day, hours) for day, hours in lengths if hours != 24]


def test_the_days_of_the_clock_change_are_23_and_25_hours_long(page):
    # Given one reply in every hour of each such day, and of the days beside it
    changes = _clock_changes()
    if not changes:
        pytest.skip("this machine's clock never changes")
    for day, _ in changes:
        for at in range(local(day - timedelta(days=1)), local(day + timedelta(days=2)), 3600):
            page.used(at)

    # Then the day holds as many as the clock shows, and its neighbours 24
    days = page.days()
    for day, hours in changes:
        around = [days[(day + timedelta(days=n)).isoformat()]["values"]["codex:m-1"]["requests"] for n in (-1, 0, 1)]
        assert around == [24, hours, 24]


def test_hours_are_this_machines_and_end_with_the_current_one(page):
    page.used(local(TODAY, 12, 5), requests=4)
    page.used(local(days_ago(1), 13), requests=2)  # 24 hours back, the first hour shown
    page.used(local(days_ago(1), 12, 45), requests=9)  # just before it
    series = page.read(grain="hour", span=24)
    starts = [datetime.fromisoformat(bucket["start"]) for bucket in series["buckets"]]
    assert [int(start.timestamp()) for start in starts] == [local(days_ago(1), 13) + n * 3600 for n in range(24)]
    assert all(start.utcoffset() == start.astimezone().utcoffset() for start in starts)
    counted = [bucket["values"]["codex:m-1"]["requests"] for bucket in series["buckets"] if bucket["values"]]
    assert counted == [2, 4]
    assert series["utc_offset_minutes"] * 60 == datetime(2026, 12, 16, 12).astimezone().utcoffset().total_seconds()


# ---------------------------------------------------------------- no data is not zero


def test_active_without_metering_is_not_zero(page):
    # Given three dispatches on a day before any metering, one of them a duplicate row
    for hour in (9, 10):
        page.opened(local(days_ago(40), hour))
    page.opened(local(days_ago(40), 11), excluded="duplicate_transcript")
    page.used(local(days_ago(3)), harness=CC)
    day = page.days()[days_ago(40).isoformat()]
    assert (day["state"], day["values"], day["unmeasured"], day["active"]) == ("unmeasured", {}, {CC: 2}, True)


def test_one_host_metered_names_the_other(page):
    # Given Codex metered, and Claude Code dispatches of that day from before its metering
    page.used(local(days_ago(40), 9), requests=6)
    page.opened(local(days_ago(40), 9))
    page.opened(local(days_ago(40), 9), harness=CODEX)
    page.opened(local(days_ago(40), 9), harness=None)  # names no host, so it shows nothing about Claude Code
    page.used(local(days_ago(3)), harness=CC)
    day = page.days()[days_ago(40).isoformat()]
    assert (day["state"], day["unmeasured"]) == ("partial", {CC: 1})
    assert day["values"]["codex:m-1"]["requests"] == 6


def test_a_day_without_use_is_zero(page):
    # Given both hosts metered, and a session left open over a day nobody worked
    for harness in (CC, CODEX):
        page.used(local(days_ago(10)), harness=harness)
    page.opened(local(days_ago(8), 9), last=local(days_ago(5), 9), role="leader")
    day = page.days()[days_ago(6).isoformat()]
    assert (day["state"], day["values"], day["unmeasured"], day["active"]) == ("measured", {}, {}, False)


def test_a_session_left_open_before_metering_began_is_not_zero(page):
    # Given the same session, but Claude Code metered only later: what it did then is unknown
    page.opened(local(days_ago(8), 9), last=local(days_ago(5), 9), role="leader")
    page.used(local(days_ago(3)), harness=CC)
    days = page.days()
    begun, between, ended = (days[days_ago(n).isoformat()] for n in (8, 6, 5))
    assert [day["state"] for day in (begun, between, ended)] == ["unmeasured"] * 3
    assert between["unmeasured"] == {CC: 1}
    # It began and ended with work; the day between is not known to be active
    assert [day["active"] for day in (begun, between, ended)] == [True, False, True]


def test_before_the_first_record_is_unknown(page):
    page.opened(local(days_ago(20), 15))
    page.used(local(days_ago(19), 9))
    series = page.read(grain="day", span=365)
    states = {bucket["start"]: bucket["state"] for bucket in series["buckets"]}
    assert states[days_ago(21).isoformat()] == "no_record"
    assert states[days_ago(20).isoformat()] == "unmeasured"
    assert states[days_ago(10).isoformat()] == "measured"
    assert series["recorded_from"] == days_ago(20).isoformat()


def test_an_empty_database_has_no_record_of_any_day(page):
    series = page.read(grain="day", span=365)
    assert {bucket["state"] for bucket in series["buckets"]} == {"no_record"}
    assert (series["groups"], series["coverage"]) == ([], {})
    assert series["recorded_from"] is None and series["last_used_at"] is None


def test_hours_before_metering_began_are_unmeasured_and_later_ones_are_not_doubted(page):
    # Given a session open all day, metered since 09:00 today
    page.opened(local(days_ago(1), 8), last=local(TODAY, 12), role="leader")
    page.used(local(TODAY, 9), harness=CC, written=local(TODAY, 9))
    hours = {bucket["start"][:13]: bucket["state"] for bucket in page.read(grain="hour", span=24)["buckets"]}
    assert hours[f"{TODAY}T08"] == "unmeasured"
    assert (hours[f"{TODAY}T09"], hours[f"{TODAY}T10"], hours[f"{TODAY}T12"]) == ("measured",) * 3


def test_coverage_says_since_when_and_since_when_completely(page):
    # Given Claude Code rows filled in ten days later, and Codex rows filled in from its journal
    for harness in (CC, CODEX):
        page.used(local(days_ago(30), 9), harness=harness, written=local(days_ago(20), 9))
        page.used(local(days_ago(19), 9), harness=harness)
    filled, live = days_ago(30).isoformat(), days_ago(20).isoformat()
    assert page.read(grain="day", span=365)["coverage"] == {
        CC: {"measured_from": filled, "complete_from": live, "backfilled_until": live},
        CODEX: {"measured_from": filled, "complete_from": filled, "backfilled_until": live},
    }


def test_a_day_says_whether_its_number_is_all_of_it(page):
    # Given Claude Code live since twenty days ago and filled in before, Codex complete throughout
    page.used(local(days_ago(30), 9), harness=CC, written=local(days_ago(20), 9))
    page.used(local(days_ago(30), 9), project="codex-only")
    page.used(local(days_ago(20), 9), harness=CC)
    page.used(local(days_ago(10), 9))
    page.opened(local(days_ago(10), 9))

    complete = {start: day["complete"] for start, day in page.days().items()}
    assert not complete[days_ago(30).isoformat()]  # older sessions may be missing
    assert complete[days_ago(20).isoformat()]  # the day live metering began
    assert not complete[days_ago(10).isoformat()]  # a Claude Code session nobody metered
    assert complete[days_ago(5).isoformat()]  # nothing was used
    assert not complete[days_ago(60).isoformat()]  # no record at all
    # What Claude Code lacks says nothing about a project only Codex worked on
    assert page.days(project_id="codex-only")[days_ago(30).isoformat()]["complete"]


def test_live_metering_needs_no_backfill(page):
    page.used(local(days_ago(3), 9), harness=CC, written=local(days_ago(3), 9, 5))
    since = days_ago(3).isoformat()
    assert page.read(grain="day", span=365)["coverage"] == {
        CC: {"measured_from": since, "complete_from": since, "backfilled_until": None},
    }


# ---------------------------------------------------------------- groups and filters


def test_usage_without_a_project_stands_apart(page):
    page.used(local(TODAY, 9), project=None, requests=3)
    page.used(local(TODAY, 9), project="p-1", requests=4)
    split = page.read(grain="day", span=7, group_by="project")
    assert [(group["key"], group["color"]) for group in split["groups"]] == [("p-1", 1), ("unassigned", None)]
    assert split["buckets"][-1]["values"]["unassigned"]["requests"] == 3
    alone = page.days(project_id="unassigned")[TODAY.isoformat()]["values"]
    assert {key: value["requests"] for key, value in alone.items()} == {"codex:m-1": 3}


def test_a_project_is_named_and_one_that_is_gone_is_not(repo_and_client, page):
    repo, _ = repo_and_client
    project = asyncio.get_event_loop().run_until_complete(repo.create_project(name="Atlas", root_path="/tmp/atlas"))
    page.used(local(TODAY, 9), project=project.id)
    page.used(local(TODAY, 10), project="deleted")
    groups = page.read(grain="day", span=7, group_by="project")["groups"]
    assert {group["key"]: group["label"] for group in groups} == {project.id: "Atlas", "deleted": None}


def test_a_project_alone_equals_its_share_of_the_whole(page):
    used = [("p-1", "m-1"), ("p-2", "m-1"), ("p-1", "m-2"), (None, "m-2"), ("p-2", "m-3")]
    for n, (project, model) in enumerate(used):
        for back in range(5):
            page.used(local(days_ago(back), 9 + n), project=project, model=model, requests=n + back + 1,
                      layers=(n, 10 * n + back, 0, 7))
    whole = page.read(grain="day", span=7, group_by="project")["buckets"]
    for project in ("p-1", "p-2", "unassigned"):
        alone = page.read(grain="day", span=7, project_id=project)["buckets"]
        for together, own in zip(whole, alone, strict=True):
            expected = together["values"].get(project)
            for count in ("requests", "output_tokens", "input_tokens", "cache_read_tokens"):
                assert sum(value[count] for value in own["values"].values()) == (expected[count] if expected else 0)


def test_models_beyond_seven_are_one_group_that_names_them(page):
    for n in range(1, 10):
        page.used(local(days_ago(10 - n), 9), model=f"m-{n}", requests=n)
    series = page.read(grain="day", span=30)
    # m-1 and m-2 had the fewest requests; the rest are numbered in order of first use
    assert [(group["key"], group["color"]) for group in series["groups"]] == [
        *((f"codex:m-{n}", n - 2) for n in range(3, 10)), ("other", None),
    ]
    assert series["groups"][-1]["members"] == [
        {"key": f"codex:{model}", "label": model, "harness": CODEX, "requests": requests}
        for model, requests in (("m-2", 2), ("m-1", 1))
    ]


def test_unfolded_every_project_has_its_own_numbers(page):
    for n in range(9):
        page.used(local(days_ago(n), 9), project=f"p-{n}", requests=20 - n)
    page.used(local(TODAY, 9), project=None, requests=50)
    asked = {"grain": "day", "span": 30, "group_by": "project"}

    folded = {group["key"]: group for group in page.read(**asked)["groups"]}
    assert [member["key"] for member in folded.pop("other")["members"]] == ["p-7", "p-8"]

    split = page.read(**asked, fold=False)
    assert {group["key"] for group in split["groups"]} == {*(f"p-{n}" for n in range(9)), "unassigned"}
    assert all(group["members"] == [] for group in split["groups"])
    used = {key: value["requests"] for bucket in split["buckets"] for key, value in bucket["values"].items()}
    assert used == {**{f"p-{n}": 20 - n for n in range(9)}, "unassigned": 50}
    # The seven with a colour keep it; the others have none.
    colours = {key: group["color"] for key, group in folded.items()}
    assert {group["key"]: group["color"] for group in split["groups"]} == {**colours, "p-7": None, "p-8": None}


def test_a_model_keeps_its_colour_in_every_view(page):
    page.used(local(days_ago(90), 9), model="m-old", project="p-1", requests=50)
    page.used(local(days_ago(9), 9), model="m-new", project="p-2", requests=90)
    page.used(local(TODAY, 9), model="m-new", project="p-2")
    views = [{"grain": "day", "span": 365}, {"grain": "hour", "span": 24},
             {"grain": "day", "span": 30, "project_id": "p-2"}]
    for view in views:
        colors = {group["key"]: group["color"] for group in page.read(**view)["groups"]}
        assert colors["codex:m-new"] == 2


def test_usage_splits_and_filters_by_machine(page):
    page.used(local(TODAY, 9), node="", requests=1)
    page.used(local(TODAY, 9), node="desk", requests=2)
    page.used(local(TODAY, 9), node="lab", requests=4)
    page.opened(local(days_ago(9)), node="lab")
    split = page.read(grain="day", span=7, group_by="node")
    assert {key: value["requests"] for key, value in split["buckets"][-1]["values"].items()} == {
        "node:": 1, "node:desk": 2, "node:lab": 4,
    }
    assert {group["key"]: group["label"] for group in split["groups"]} == {
        "node:": None, "node:desk": "desk", "node:lab": "lab",
    }
    for origin, requests in (("", 1), ("desk", 2)):
        alone = page.read(grain="day", span=365, origin=origin)
        assert alone["buckets"][-1]["values"]["codex:m-1"]["requests"] == requests
        assert alone["recorded_from"] == TODAY.isoformat()  # the other machine's history is not this one's


def test_a_host_alone_equals_its_share_of_the_whole(page):
    # Given two hosts on the same days, projects and model, and a day each was open without usage
    for back in range(3):
        for harness, share in ((CC, 1), (CODEX, 10)):
            for project in ("p-1", None):
                page.used(local(days_ago(back), 9), harness=harness, project=project, requests=share + back,
                          layers=(share, 2 * share, 3 * share, back * share))
    page.opened(local(days_ago(5), 9), harness=CC)
    page.opened(local(days_ago(6), 9), harness=CODEX)
    page.opened(local(days_ago(7), 9), harness=None)  # names no host, so it is no one's activity

    # When everything and each host are read
    for narrowed in ({}, {"project_id": "p-1"}, {"project_id": "unassigned"}):
        whole, cc, codex = (page.read(grain="day", span=30, group_by="none", **narrowed, **host)["buckets"]
                            for host in ({}, {"harness": CC}, {"harness": CODEX}))

        # Then the two add up to everything, layer by layer, and each day has only the host asked for
        for together, *each in zip(whole, cc, codex, strict=True):
            for count in (*TOKEN_LAYERS, "requests"):
                shares = [step["values"]["all"][count] for step in each if step["values"]]
                assert sum(shares) == (together["values"]["all"][count] if together["values"] else 0), count
    assert cc[-1]["values"]["all"]["output_tokens"] == 2
    assert {group["harness"] for group in page.read(grain="day", span=7, harness=CC)["groups"]} == {CC}

    # And a day is active for the host that was
    def active(**host):
        return [back for back in range(30) if page.days(**host)[days_ago(back).isoformat()]["active"]]
    assert (active(), active(harness=CC), active(harness=CODEX)) == ([0, 1, 2, 5, 6, 7], [0, 1, 2, 5], [0, 1, 2, 6])


def test_which_hosts_have_usage_does_not_depend_on_the_one_asked_for(page):
    page.used(local(days_ago(40), 9), harness=CC, project="p-1")
    page.used(local(TODAY, 9), harness=CODEX)
    for narrowed in ({}, {"harness": CC}, {"harness": CODEX}, {"project_id": "p-1", "harness": CODEX}):
        assert set(page.read(grain="hour", span=24, **narrowed)["coverage"]) == {CC, CODEX}


def test_a_host_the_service_does_not_know_is_refused(page):
    page.read(expect=422, grain="day", span=7, harness="nobody")


def test_everything_can_be_one_group(page):
    page.used(local(TODAY, 9), model="m-1", requests=2)
    page.used(local(TODAY, 9), harness=CC, model="m-2", requests=3)
    series = page.read(grain="day", span=7, group_by="none")
    assert [group["key"] for group in series["groups"]] == ["all"]
    assert series["buckets"][-1]["values"]["all"]["requests"] == 5


def test_the_last_use_is_dated_in_scope(page):
    page.used(local(days_ago(2), 21, 40), project="p-1")
    page.used(local(days_ago(1), 8), project="p-2")
    quiet = page.read(grain="hour", span=24, project_id="p-1")
    assert not any(bucket["values"] for bucket in quiet["buckets"])
    assert datetime.fromisoformat(quiet["last_used_at"]).timestamp() == local(days_ago(2), 21, 30)
    assert quiet["last_used_at"][:16] == f"{days_ago(2)}T21:30"
    assert page.read(grain="hour", span=24, project_id="nobody")["last_used_at"] is None


def test_a_span_the_page_does_not_have_is_refused(page):
    assert "7、30、90、365" in page.read(expect=400, grain="day", span=8)["detail"]
    assert "24、48、72" in page.read(expect=400, grain="hour", span=365)["detail"]


def test_no_answer_sums_the_layers(page):
    page.used(local(TODAY, 9), layers=(11, 22, 33, 44))
    body = str(page.read(grain="day", span=7))
    assert "total" not in body and str(11 + 22 + 33 + 44) not in body
