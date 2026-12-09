"""Pricing a cycle's never-priced requests at the current catalog (task 79ba5f70).

The definition (``plan_repricing``) on samples built through production pricing
validation, and its merge into the full-history estimate.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from aiteam.services import plan_repricing
from aiteam.services.plan_pricing import estimate_pricing_plan_capacity, fold_window
from aiteam.services.plan_repricing import merge, never_priced, reprice_cycle
from aiteam.services.pricing import catalog_digest, quote_requests
from aiteam.types import PricingCatalog, PricingPlanRepricing, PricingPlanSample, PricingQuoteRequest

from .._plan_pricing_fixtures import BASE, catalog, entry, price_snapshot

SPARK = "gpt-5.3-codex-spark"
SOURCE = "https://developers.openai.com/api/docs/pricing"
NOW = BASE + timedelta(hours=1)
# model-b at (10, 1, 15, 20) per million: (500*10 + 200*1 + 300*15 + 100*20) / 1M.
MODEL_B = Decimal("0.0117")


def variant(base: PricingCatalog, version: str, **changes) -> PricingCatalog:
    return PricingCatalog.model_validate({**base.model_dump(mode="json"), "version": version, **changes})


def records(base: PricingCatalog) -> list[dict]:
    return base.model_dump(mode="json")["records"]


CURRENT = catalog("current")
EARLIER = variant(CURRENT, "earlier", records=[record for record in records(CURRENT) if record["model"] != "model-b"])


def sample(entries, price_catalog, *, start, end, complete=None) -> PricingPlanSample:
    entries = list(entries)
    quotes = [quote_requests(PricingQuoteRequest(requests=[item.request for item in entries[i:i + 1000]]),
                             price_catalog) for i in range(0, len(entries), 1000)]
    sources = {item.service_tier_source for item in entries}
    mode = ("launch_requested" if "launch_requested" in sources
            else "logged_tier" if any(item.request.service_tier not in {"standard", "default"} for item in entries)
            else "standard_equivalent")
    return PricingPlanSample(
        pricing_mode=mode, catalog_version=price_catalog.version, catalog_sha256=catalog_digest(price_catalog),
        interval_start=start, interval_end=end, entries=entries, quotes=quotes,
        complete=all(quote.complete for quote in quotes) and not sources & {"standard_assumption", "launch_requested"}
        if complete is None else complete,
    )


def snap(identifier, seconds, percent=21, entries=(), price_catalog=EARLIER):
    at = BASE + timedelta(seconds=seconds)
    pricing = sample(entries, price_catalog, start=at - timedelta(seconds=10), end=at)
    start = at - timedelta(seconds=10)
    return price_snapshot(identifier, at=at, percent=percent, pricing=pricing, start=start, binding=start)


def request(identifier, seconds, **changes):
    return entry(identifier, at=BASE + timedelta(seconds=seconds), **changes)


BASELINE = snap("baseline", 0, 20)
ANCHOR = (BASELINE.observed_at, BASELINE.snapshot_id)


def ids(entries) -> list[str]:
    return [item.request.request_id for item in entries]


def estimate(snapshots, price_catalog=CURRENT):
    (result,) = estimate_pricing_plan_capacity(snapshots, now=NOW, catalog=price_catalog)
    return result


# ---------------------------------------------------------------- which requests


@pytest.mark.parametrize("order", ["unpriced_first", "priced_first"])
def test_a_request_any_sample_priced_keeps_that_price_and_counts_once(order):
    catalogs = (EARLIER, CURRENT) if order == "unpriced_first" else (CURRENT, EARLIER)
    history = [BASELINE] + [snap(f"s{index}", 10 * (index + 1), entries=[request("R", 5, model="model-b")],
                                 price_catalog=price_catalog) for index, price_catalog in enumerate(catalogs)]
    assert never_priced(history, ANCHOR) == []
    result = estimate(history, variant(CURRENT, "dearer", records=[
        {**record, "rates": {**record["rates"], "output": "999"}} for record in records(CURRENT)]))
    assert (result.delta_usd, result.priced_request_count, result.unpriced_request_count) == (MODEL_B, 1, 0)
    # Unpriced first, the samples' settlement counts it unpriced too (as before): repriced, it adds nothing.
    # Priced first, the samples left nothing unpriced and nothing is merged.
    assert (result.repriced_request_count, result.repriced_usd) == (
        (0, Decimal(0)) if order == "unpriced_first" else (None, None))


def test_the_first_unpriced_occurrence_after_the_anchor_is_taken_and_spark_is_left_out():
    spark_catalog = variant(EARLIER, "spark", records=[*records(EARLIER), {**records(EARLIER)[0], "model": SPARK}],
                            aliases={"model-alias": "model-a", "model-s": SPARK})
    history = [
        BASELINE,
        snap("s1", 10, entries=[request("before-anchor", -5, model="model-b"), request("R", 5, model="model-b",
                                                                                    output_tokens=100)]),
        snap("s2", 20, entries=[request("R", 5, model="model-b", output_tokens=900)]),
        snap("s3", 30, entries=[request("spark", 25, model="model-s"), request("plain-spark", 26, model=SPARK)],
             price_catalog=spark_catalog),
    ]
    gaps = never_priced(history, ANCHOR)
    assert ids(gaps) == ["R"] and gaps[0].request.output_tokens == 100
    assert reprice_cycle(history, ANCHOR, CURRENT).total == MODEL_B


def test_a_model_the_current_catalog_counts_as_spark_is_neither_priced_nor_unpriced():
    current = variant(CURRENT, "current-spark", records=[*records(CURRENT), {**records(CURRENT)[0], "model": SPARK}],
                      aliases={"model-alias": "model-a", "model-s": SPARK})
    history = [BASELINE, snap("s1", 10, entries=[request("S", 5, model="model-s"), request("B", 6, model="model-b")])]
    result = reprice_cycle(history, ANCHOR, current)
    assert (result.priced, result.total, result.unpriced, result.unpriced_models) == (1, MODEL_B, 0, [])


def test_what_the_current_catalog_cannot_price_stays_unpriced_and_named():
    history = [BASELINE, snap("s1", 10, entries=[request("X", 5, model="model-x"), request("Y", 6, model="model-y"),
                                                 request("B", 7, model="model-b")])]
    result = reprice_cycle(history, ANCHOR, CURRENT)
    assert (result.priced, result.total, result.unpriced, result.unpriced_models) == (
        1, MODEL_B, 2, ["model-x", "model-y"])


def test_a_known_model_missing_a_tier_or_an_input_band_is_priced_at_its_own_tier_and_length():
    data = records(CURRENT)
    short_only = variant(CURRENT, "short-only", records=[record for record in data if record["max_input_tokens"]])
    flex = {**data[0], "tier": "flex", "min_input_tokens": 0, "max_input_tokens": None,
            "rates": {"input": "1", "cached_input": ".1", "cache_write": "1.5", "output": "5"}}
    history = [BASELINE, snap("s1", 10, price_catalog=short_only, entries=[
        request("flex", 5, service_tier="flex"), request("long", 6, input_tokens=300000)])]
    assert [item.reason for quote in history[1].pricing.quotes for item in quote.items] == [
        "service_tier_not_in_catalog", "input_interval_not_in_catalog"]
    result = reprice_cycle(history, ANCHOR, variant(CURRENT, "full", records=[*data, flex]))
    # flex at (1, .1, 1.5, 5): (500*1 + 200*.1 + 300*1.5 + 100*5) / 1M; the long request in
    # model-a's long band (4, .4, 6, 15): (299500*4 + 200*.4 + 300*6 + 100*15) / 1M.
    assert (result.priced, result.unpriced) == (2, 0)
    assert result.total == Decimal("0.00147") + Decimal("1.20138")


def test_a_model_the_earlier_catalog_listed_as_unpriced_is_priced_when_the_current_one_has_it():
    listed = variant(EARLIER, "listed", unpriced_models=[
        {"model": "model-b", "reason": "model_not_in_catalog", "source_url": SOURCE}])
    history = [BASELINE, snap("s1", 10, price_catalog=listed, entries=[request("B", 5, model="model-b")])]
    assert history[1].pricing.quotes[0].items[0].canonical_model == "model-b"
    result = reprice_cycle(history, ANCHOR, CURRENT)
    assert (result.priced, result.total) == (1, MODEL_B)


def test_assumed_and_launch_requested_tiers_are_counted_and_the_mode_follows():
    assumed = request("assumed", 5, model="model-b").model_copy(update={"service_tier_source": "standard_assumption"})
    launched = request("launched", 6, model="model-b").model_copy(update={
        "service_tier_source": "launch_requested", "launch_id": "bound-launch"})
    history = [BASELINE, snap("s1", 10, entries=[assumed, launched])]
    result = reprice_cycle(history, ANCHOR, CURRENT)
    assert (result.priced, result.assumed, result.requested) == (2, 1, 1)
    cycle, _ = fold_window(history)
    assert cycle.pricing.pricing_mode == "launch_requested"  # the sample's own mode, kept
    plain = fold_window([BASELINE, snap("s1", 10, entries=[request("B", 5, model="model-b")])])[0]
    assert plain.pricing.pricing_mode == "standard_equivalent"
    merged = merge(plain, result)
    assert (merged.pricing.pricing_mode, merged.requested, merged.assumed, merged.priced) == (
        "launch_requested", 1, 1, 2)
    plain_history = [BASELINE, snap("s1", 10, entries=[request("B", 5, model="model-b")])]
    assert merge(plain, reprice_cycle(plain_history, ANCHOR, CURRENT)).pricing.pricing_mode == "standard_equivalent"
    # The reason stays the samples' own: the sample that left B unpriced was incomplete.
    assert estimate(plain_history).reason_code == "pricing_incomplete"


def test_the_reason_describes_the_samples_even_when_the_repricing_fills_the_gap():
    """Review finding: a gap repriced at an assumed tier turned the samples' reason
    (the latest sample carried no prices) into ``pricing_incomplete``."""
    history = [BASELINE, snap("s1", 10, entries=[request("B", 5, model="model-b")]),
               price_snapshot("s2", at=BASE + timedelta(seconds=20), percent=22, unavailable=True)]
    without, shown = estimate(history, None), estimate(history)
    assert without.reason_code == shown.reason_code == "pricing_unavailable"
    assert (shown.repriced_request_count, shown.assumed_tier_request_count, shown.unpriced_request_count) == (1, 1, 0)


def test_more_than_a_thousand_gaps_are_quoted_in_chunks_and_sum_exactly(monkeypatch):
    count = 1500
    quoted = []
    real = plan_repricing.quote_requests
    monkeypatch.setattr(plan_repricing, "quote_requests",
                        lambda body, price_catalog: quoted.append(len(body.requests)) or real(body, price_catalog))
    entries = [request(f"r{index:04d}", 5, model="model-b", output_tokens=index + 1) for index in range(count)]
    history = [BASELINE, snap("s1", 10, entries=entries)]
    result = reprice_cycle(history, ANCHOR, CURRENT)
    # Each by hand: (500*10 + 200*1 + 300*15 + (i + 1)*20) / 1M.
    by_hand = sum((Decimal(500 * 10 + 200 * 1 + 300 * 15 + (index + 1) * 20) / Decimal(1_000_000)
                   for index in range(count)), Decimal(0))
    assert quoted == [1000, 500]
    assert (result.priced, str(result.total)) == (count, str(by_hand))


def test_the_same_input_gives_the_same_bytes():
    history = [BASELINE, snap("s1", 10, entries=[request("B", 5, model="model-b"), request("X", 6, model="model-x"),
                                                 request("A", 7, model="model-a", input_tokens=200000)],
                              price_catalog=variant(EARLIER, "no-long", records=[
                                  record for record in records(EARLIER) if record["max_input_tokens"]]))]
    first, second = reprice_cycle(history, ANCHOR, CURRENT), reprice_cycle(list(history), ANCHOR, CURRENT)
    assert first == second and first.model_dump_json() == second.model_dump_json()
    assert PricingPlanRepricing.model_validate(first.model_dump(mode="json")) == first  # the child's reply, read back


# ---------------------------------------------------------------- merged into the full estimate


def test_the_full_estimate_adds_the_repriced_requests_and_discloses_them():
    history = [BASELINE, snap("s1", 10, entries=[request("A", 5), request("B", 6, model="model-b"),
                                                 request("X", 7, model="model-x")])]
    without = estimate(history, None)
    assert (without.unpriced_request_count, without.repriced_request_count) == (2, None)
    shown = estimate(history)
    # model-a at (2, .2, 3, 10): (500*2 + 200*.2 + 300*3 + 100*10) / 1M.
    assert shown.delta_usd == Decimal("0.00294") + MODEL_B
    assert (shown.priced_request_count, shown.unpriced_request_count, shown.unpriced_models) == (2, 1, ["model-x"])
    assert (shown.repriced_request_count, shown.repriced_usd, shown.repricing_catalog_version,
            shown.repricing_catalog_sha256) == (1, MODEL_B, "current", catalog_digest(CURRENT))
    assert shown.catalog_version == "earlier"  # the latest sample's catalog, as before
    priced_only = [BASELINE, snap("s1", 10, entries=[request("A", 5)])]
    assert estimate(priced_only).repriced_request_count is None  # nothing unpriced: not merged


# ---------------------------------------------------------------- linear in the requests


class _Counted(list):
    visits = 0

    def __iter__(self):
        for item in super().__iter__():
            _Counted.visits += 1
            yield item


def _counted(history):
    """The same samples, their quote items counted as they are visited."""
    return [SimpleNamespace(observed_at=row.observed_at, snapshot_id=row.snapshot_id, pricing=SimpleNamespace(
        entries=row.pricing.entries, quotes=[SimpleNamespace(items=_Counted(quote.items))
                                             for quote in row.pricing.quotes]))
            for row in history]


@pytest.mark.parametrize("count", [1024, 4096])
def test_each_sample_item_is_visited_once_and_each_gap_quoted_once(monkeypatch, count):
    """Gaps a later sample prices one by one are dropped, never re-added: no quadratic path."""
    lines = []
    real = plan_repricing.quote_requests
    monkeypatch.setattr(plan_repricing, "quote_requests",
                        lambda body, price_catalog: lines.append(len(body.requests)) or real(body, price_catalog))
    gaps = [request(f"g{index:05d}", 5, model="model-b") for index in range(count)]
    later = count // 4
    history = [BASELINE, snap("all", 10, entries=gaps)] + [
        snap(f"priced-{index:05d}", 20 + index, entries=[gaps[index]], price_catalog=CURRENT)
        for index in range(later)]
    _Counted.visits = 0
    result = reprice_cycle(_counted(history), ANCHOR, CURRENT)
    assert sum(lines) == count - later == result.priced
    assert _Counted.visits == count + later  # every item of every sample, once
