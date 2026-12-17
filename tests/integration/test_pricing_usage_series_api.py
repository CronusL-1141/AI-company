"""What usage over time cost, as the overview page asks for it: GET /api/pricing/usage-series.

Amounts are given here in 10^-12 dollars, as they are stored. ``USD`` is one dollar.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from aiteam.api.routes import pricing_usage as pricing_routes
from aiteam.api.routes import usage as usage_routes
from aiteam.clock import from_timestamp
from aiteam.storage.models import CodexUsageChargeModel, PricingCatalogPeriodModel, UsageImportModel
from aiteam.sync import context as sync_context

from ._usage_page import CC, CODEX, TODAY, Page, days_ago, local

USD = 10**12
NOW = local(TODAY, 12, 10)


class AmountPage(Page):
    """The page's database, and what its amounts are read from besides the ledger."""

    _responses = 0

    def amounts(self, expect: int = 200, **query) -> dict:
        return self.read(expect, path="/api/pricing/usage-series", **query)

    def charge(self, at: int, *, status: str, tried_at: int | None = None) -> None:
        """One response entered to be priced; ``tried_at``: since when the last price list it was tried at is in use."""
        self._responses += 1
        self.add(CodexUsageChargeModel(
            response_id=f"response-{self._responses}", occurred_at=from_timestamp(at), status=status,
            catalog_from=None if tried_at is None else from_timestamp(tried_at)))

    def price_list(self, version: str, since: int) -> None:
        self.add(PricingCatalogPeriodModel(
            in_use_from=from_timestamp(since), version=version, catalog_sha256=version.rjust(64, "0"), origin="bundled",
            payload={"version": version}))


@pytest.fixture
def page(integration_client, monkeypatch) -> AmountPage:
    for routes in (usage_routes, pricing_routes):
        monkeypatch.setattr(routes, "utc_now", lambda: from_timestamp(NOW))
    return AmountPage(integration_client)


def day_of(series: dict, day=TODAY) -> dict:
    return next(bucket for bucket in series["buckets"] if bucket["start"] == day.isoformat())


def total(bucket: dict) -> Decimal:
    return sum((Decimal(value["amount_usd"]) for value in bucket["values"].values() if value["amount_usd"]), Decimal(0))


def test_a_days_amount_is_the_exact_sum_of_its_requests(page):
    # Given two sessions priced today, one at a fraction of a cent
    page.used(local(TODAY, 9), requests=3, amount=7_000 * USD + 1)
    page.used(local(TODAY, 11), requests=2, amount=596 * USD + 800_000_000_000, assumed=1)

    # When the year is read by day
    series = page.amounts(grain="day", span=365)

    # Then today's group has their exact sum, as a decimal string
    assert len(series["buckets"]) == 365
    assert day_of(series) == {"start": TODAY.isoformat(), "unpriced": {}, "values": {"codex:m-1": {
        "amount_usd": "7596.800000000001", "priced_requests": 5, "unpriced_requests": 0, "assumed_tier_requests": 1}}}
    assert (series["basis"], series["currency"]) == ("api_equivalent", "USD")


def test_an_amount_is_written_out_whatever_its_size(page):
    page.used(local(days_ago(1), 9), amount=1)
    page.used(local(TODAY, 9), amount=9_000_000 * USD)
    page.used(local(days_ago(2), 9), amount=0)
    amounts = [day_of(page.amounts(grain="day", span=7), day)["values"]["codex:m-1"]["amount_usd"]
               for day in (days_ago(2), days_ago(1), TODAY)]
    assert amounts == ["0.000000000000", "0.000000000001", "9000000.000000000000"]


def test_one_day_comes_to_the_same_amount_in_every_view(page):
    # Given a day of two models in two projects
    page.used(local(TODAY, 9), model="m-1", project="p-1", amount=USD // 3)
    page.used(local(TODAY, 9, 20), model="m-2", project="p-1", amount=2 * USD + 7)
    page.used(local(TODAY, 11), model="m-1", project=None, amount=5 * USD)
    page.used(local(days_ago(1), 11), model="m-1", project="p-2", amount=90 * USD)
    expected = Decimal(7 * USD + USD // 3 + 7) / USD

    # When it is read by model, by project, as one group, as a week, as a year and by the hour
    # Then every view adds up to the same amount
    for span in (7, 365):
        for split in ("model", "project", "none"):
            assert total(day_of(page.amounts(grain="day", span=span, group_by=split))) == expected, (span, split)
    hours = page.amounts(grain="hour", span=24)["buckets"]
    assert sum(total(hour) for hour in hours if hour["start"].startswith(TODAY.isoformat())) == expected
    alone = [total(day_of(page.amounts(grain="day", span=365, project_id=each))) for each in ("p-1", "unassigned")]
    assert sum(alone) == expected and len(set(alone)) == 2


def test_the_amounts_of_the_hosts_add_up_to_everything(page):
    # Given both hosts in one project and model, some requests of each without an amount
    for back in range(3):
        page.used(local(days_ago(back), 9), harness=CC, project="p-1", requests=5, amount=3 * USD + back, priced=4)
        page.used(local(days_ago(back), 9), harness=CODEX, project="p-1", requests=9, amount=70 * USD, priced=7)
    page.charge(local(TODAY, 9), status="awaiting")

    for split in ("model", "project", "none"):
        everything, cc, codex = (page.amounts(grain="day", span=7, group_by=split, **host)
                                 for host in ({}, {"harness": CC}, {"harness": CODEX}))
        for whole, *each in zip(*(answer["buckets"] for answer in (everything, cc, codex)), strict=True):
            assert total(whole) == sum(map(total, each))
            for count in ("priced_requests", "unpriced_requests"):
                assert sum(value[count] for value in whole["values"].values()) == sum(
                    value[count] for step in each for value in step["values"].values())
        assert total(day_of(cc)) == Decimal(3)
        assert [unpriced["harness"] for unpriced in cc["unpriced"]] == [CC]
    # Only Codex requests wait for a price.
    assert [answer["pending_requests"] for answer in (everything, cc, codex)] == [1, 0, 1]
    page.amounts(expect=422, grain="day", span=7, harness="nobody")


def test_the_groups_and_steps_are_those_of_the_usage_series(page):
    # Given more models than there are colours, the most used ones first
    for number in range(9):
        page.used(local(TODAY, 9), model=f"m-{number}", requests=20 - number, amount=USD)

    # When both series are read
    for query in ({"grain": "day", "span": 30}, {"grain": "hour", "span": 24, "group_by": "project"}):
        usage, amounts = page.read(**query), page.amounts(**query)

        # Then the same steps have the same group keys, the folded group included
        assert [(step["start"], set(step["values"])) for step in usage["buckets"]] == (
            [(step["start"], set(step["values"])) for step in amounts["buckets"]])
    folded = day_of(page.amounts(grain="day", span=30))["values"]["other"]
    assert (folded["amount_usd"], folded["priced_requests"]) == ("2.000000000000", 12 + 13)


def test_unfolded_every_project_has_its_own_amount(page):
    for n in range(9):
        page.used(local(days_ago(n), 9), project=f"p-{n}", requests=20 - n, amount=(n + 1) * USD, priced=19 - n)
    asked = {"grain": "day", "span": 30, "group_by": "project"}
    assert "other" in {key for bucket in page.amounts(**asked)["buckets"] for key in bucket["values"]}

    split = page.amounts(**asked, fold=False)
    amounts = {key: value for bucket in split["buckets"] for key, value in bucket["values"].items()}
    assert {key: Decimal(value["amount_usd"]) for key, value in amounts.items()} == {f"p-{n}": n + 1 for n in range(9)}
    assert {value["unpriced_requests"] for value in amounts.values()} == {1}


def test_requests_without_an_amount_are_counted_and_never_zero(page):
    # Given a model nobody priced, one with some of its requests priced, and one whose name is unknown
    page.used(local(TODAY, 9), harness=CC, model="c-1", requests=40)
    page.used(local(TODAY, 9), model="m-1", requests=4, amount=USD, priced=3)
    page.used(local(TODAY, 10), model="m-1", requests=2, priced=0)
    page.used(local(days_ago(3), 10), model="", requests=7)

    # When the year is read
    series = page.amounts(grain="day", span=365)

    # Then the first has no amount, the second its priced part, and both say how many are left out, by model
    today = day_of(series)
    assert today["values"] == {
        "claude-code:c-1": {"amount_usd": None, "priced_requests": 0, "unpriced_requests": 40,
                            "assumed_tier_requests": 0},
        "codex:m-1": {"amount_usd": "1.000000000000", "priced_requests": 3, "unpriced_requests": 3,
                      "assumed_tier_requests": 0},
    }
    assert today["unpriced"] == {"claude-code:c-1": 40, "codex:m-1": 3}
    assert series["unpriced"] == [
        {"key": "claude-code:c-1", "harness": CC, "model": "c-1", "requests": 40},
        {"key": "codex:", "harness": CODEX, "model": None, "requests": 7},
        {"key": "codex:m-1", "harness": CODEX, "model": "m-1", "requests": 3},
    ]
    # And it names the models however the usage is split
    assert day_of(page.amounts(grain="day", span=365, group_by="project"))["unpriced"] == today["unpriced"]


def test_a_host_without_prices_is_named(page):
    # Given usage of both hosts and not one amount yet: Claude Code has no prices, the Codex history is not priced
    page.used(local(TODAY, 9), harness=CC, model="c-1", project="p-1")
    page.used(local(TODAY, 9), model="m-1", project="p-1")
    named = lambda **query: page.amounts(grain="day", span=30, **query)["unpriced_hosts"]  # noqa: E731

    # Then only Claude Code is named, for a project too
    assert named() == named(project_id="p-1") == [CC]

    # And once any of its requests has an amount, however long ago, it has prices
    page.used(local(days_ago(40), 9), harness=CC, model="c-2", amount=USD)
    assert named() == named(project_id="p-1") == []


def test_requests_being_priced_are_counted_until_they_are_done(page):
    # Given requests entered and not priced yet, one tried at an older price list, and one no list prices
    older, latest = local(days_ago(20)), local(days_ago(2))
    page.price_list("first", older)
    page.price_list("second", latest)
    page.charge(local(TODAY, 9), status="awaiting")
    page.charge(local(days_ago(100), 9), status="awaiting")
    page.charge(local(days_ago(10), 9), status="unpriced", tried_at=older)
    page.charge(local(days_ago(10), 9), status="unpriced", tried_at=latest)
    page.charge(local(days_ago(10), 9), status="provisional", tried_at=older)
    page.charge(local(days_ago(10), 9), status="priced", tried_at=older)

    # Then those that will still be tried are being priced
    assert page.amounts(grain="day", span=365)["pending_requests"] == 3


def test_the_first_price_list_is_named_where_amounts_are_from_before_it(page):
    # Given two price lists, and usage priced from the first one's day on
    page.price_list("second", local(days_ago(1), 8))
    page.price_list("first", local(days_ago(9), 5, 19))
    page.used(local(days_ago(9), 4), amount=USD)
    page.used(local(days_ago(20), 4))
    series = page.amounts(grain="day", span=30)
    assert (series["catalog_version"], series["first_catalogs"]) == ("second", [])

    # When an earlier day has an amount too
    page.used(local(days_ago(10), 23, 45), amount=USD)

    # Then the first comes with the local moment it came into use
    series = page.amounts(grain="day", span=30)
    since = datetime.fromtimestamp(local(days_ago(9), 5, 19)).astimezone().isoformat()
    assert series["first_catalogs"] == [
        {"origin": "", "harness": CODEX, "version": "first", "in_use_from": since},
    ]
    assert series["catalog_version"] == "second"
    # But not over a week that does not reach back to it
    assert page.amounts(grain="day", span=7)["catalog_version"] is None


def test_price_history_and_current_versions_are_per_host_in_the_requested_scope(page):
    # Given old Claude amounts, unpriced dotted models, and recent Codex amounts on this computer.
    from aiteam.services.claude_tariff import first_catalog

    page.price_list("codex-local", local(days_ago(5)))
    page.used(local(days_ago(10), 10), harness=CC, model="claude-opus-5", amount=12, project="cc")
    page.used(local(days_ago(10), 11), harness=CC, model="claude-opus-5.5", project="cc")
    page.used(local(TODAY, 11), amount=USD, project="cx")

    # When the overview combines the hosts, the price history of one must not be attributed to the other.
    series = page.amounts(grain="day", span=30)
    version = first_catalog()["version"]
    assert series["catalog_version"] == "codex-local"
    assert {c["harness"]: c["version"] for c in series["catalog_versions"]} == {CC: version, CODEX: "codex-local"}
    assert [(c["harness"], c["version"]) for c in series["first_catalogs"]] == [(CC, version)]
    assert series["unpriced_hosts"] == []
    assert [(row["model"], row["requests"]) for row in series["unpriced"]] == [("claude-opus-5.5", 1)]

    # Then the old Codex field is empty when only Claude has a price. A narrower span can have neither.
    cc = page.amounts(grain="day", span=30, project_id="cc")
    assert cc["catalog_version"] is None
    assert cc["catalog_versions"] == [{"harness": CC, "version": version}]
    empty = page.amounts(grain="day", span=7, project_id="cc")
    assert empty["catalog_versions"] == empty["first_catalogs"] == []


def test_latest_claude_price_list_does_not_replace_the_first_historical_reference(page, tmp_path, monkeypatch):
    from aiteam.services import claude_pricing
    from aiteam.services.claude_tariff import first_catalog

    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    page.used(local(days_ago(10), 10), harness=CC, model="claude-opus-5", amount=12)
    current = claude_pricing.bundled_catalog().model_copy(update={
        "version": "refreshed-claude", "in_use_from": from_timestamp(NOW),
    })
    claude_pricing.save_catalog(current, clock=lambda: from_timestamp(NOW))
    series = page.amounts(grain="day", span=30)
    assert series["catalog_versions"] == [{"harness": CC, "version": "refreshed-claude"}]
    assert [(c["harness"], c["version"]) for c in series["first_catalogs"]] == [(CC, first_catalog()["version"])]


def test_two_imported_catalogs_keep_separate_hosts_even_when_their_version_names_do_not_help(page):
    imported = "import:" + "a" * 64
    since = from_timestamp(local(days_ago(2), 9))
    page.add(UsageImportModel(
        computer_id="a" * 64, name="desk", file_sha256="b" * 64, complete=True,
        imported_at=since, exported_at=since, requests=2, projects={},
        first_catalog={"version": "list-a", "in_use_from": since.isoformat(),
                       "claude": {"version": "list-b", "in_use_from": since.isoformat()}},
    ))
    for host in (CODEX, CC):
        page.used(local(days_ago(4), 9), harness=host, node=imported, amount=USD)
    series = page.amounts(grain="day", span=7, origin=imported)
    assert series["catalog_version"] is None and not series["catalog_versions"]
    assert {(c["origin"], c["harness"], c["version"]) for c in series["first_catalogs"]} == {
        (imported, CODEX, "list-a"), (imported, CC, "list-b"),
    }


def test_price_lists_are_only_named_beside_amounts_settled_here(page):
    # Given a center's price lists; its project "both" also ran on an edge, "theirs" there alone, long before
    page.price_list("first", local(days_ago(9)))
    page.used(local(days_ago(2), 9), node="desk", project="both", amount=USD)
    for project in ("both", "theirs"):
        page.used(local(days_ago(20), 9), node="lab", project=project, amount=USD)
    sync_context.set_process_node("desk", "center", own_origins=("desk",))
    try:
        seen = {name: page.amounts(grain="day", span=30, **query) for name, query in {
            "all": {}, "both": {"project_id": "both"}, "theirs": {"project_id": "theirs"},
            "lab": {"origin": "lab"}, "desk": {"origin": "desk"}}.items()}
    finally:
        sync_context.set_process_node("", "standalone", own_origins=None)

    # Then an edge's amounts come without one, however old: which list it used is not known here
    assert {name: (series["catalog_version"], series["first_catalogs"]) for name, series in seen.items()} == {
        "all": ("first", []), "both": ("first", []), "theirs": (None, []), "lab": (None, []), "desk": ("first", [])}


def test_another_machines_view_says_nothing_about_this_ones_pricing(page):
    # Given a node that syncs, with requests being priced here
    page.used(local(TODAY, 9), node="desk", amount=USD)
    page.used(local(days_ago(10), 9), node="desk", amount=USD)
    page.used(local(TODAY, 9), node="lab", amount=3 * USD)
    page.price_list("first", local(days_ago(9)))
    page.charge(local(TODAY, 9), status="awaiting")
    sync_context.set_process_node("desk", "center", own_origins=("desk",))
    try:
        seen = {origin: page.amounts(grain="day", span=30, **({} if origin is None else {"origin": origin}))
                for origin in (None, "desk", "lab")}
    finally:
        sync_context.set_process_node("", "standalone", own_origins=None)

    # Then each machine has its amounts, and only this one's views what is still priced here and since when
    assert [total(day_of(series)) for series in seen.values()] == [4, 1, 3]
    assert [series["pending_requests"] for series in seen.values()] == [1, 1, 0]
    assert [[each["origin"] for each in series["first_catalogs"]] for series in seen.values()] == (
        [["desk"], ["desk"], []])


def test_a_price_ahead_of_its_usage_row_leaves_nothing_out(page):
    # Given a cell priced for more requests than the ledger has counted so far, beside one with a gap of its own
    page.used(local(TODAY, 9), requests=2, amount=5 * USD, priced=5)
    page.used(local(TODAY, 10), requests=4, amount=USD, priced=3)

    # Then the gap is the second cell's
    assert day_of(page.amounts(grain="day", span=7))["values"]["codex:m-1"]["unpriced_requests"] == 1


def test_a_length_the_page_does_not_have_is_refused(page):
    assert "365" in page.amounts(400, grain="day", span=8)["detail"]


def test_a_local_day_starts_at_local_midnight(page):
    page.used(local(TODAY) - 1, amount=3 * USD)
    page.used(local(TODAY), amount=5 * USD)
    series = page.amounts(grain="day", span=7)
    assert (total(day_of(series, days_ago(1))), total(day_of(series))) == (3, 5)


def test_price_and_version_follow_the_usage_key_across_a_change_of_node_id(page):
    from aiteam.storage.models import PricingUsageBucketModel

    # The usage was measured before joining the sync. Its price was filled afterwards.
    at = local(TODAY, 9)
    page.used(at, harness=CC, model="claude-haiku-5-5")
    page.add(PricingUsageBucketModel(
        source_id="source-1", bucket_epoch=at, model="claude-haiku-5-5", service_tier="",
        amount_pico_usd=USD, priced_requests=1, assumed_tier_requests=0, origin_node="desk",
    ))
    sync_context.set_process_node("desk", "edge", own_origins=("", "desk"))
    try:
        result = page.amounts(grain="day", span=30, group_by="model", origin="")
    finally:
        sync_context.set_process_node("", "standalone")
    entry = day_of(result)["values"]["claude-code:claude-haiku-5-5"]
    assert (entry["amount_usd"], entry["priced_requests"], entry["unpriced_requests"]) == (
        "1.000000000000", 1, 0)
    assert result["unpriced_hosts"] == []
    assert [item["harness"] for item in result["catalog_versions"]] == [CC]
