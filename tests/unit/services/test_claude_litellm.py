"""Claude direct price snapshots built from the shared LiteLLM table."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from aiteam.config.pricing import LITELLM_TABLE_URL
from aiteam.services import claude_litellm
from aiteam.services.claude_pricing import bundled_catalog
from aiteam.services.pricing_litellm import CatalogRejected, decode_table
from aiteam.types import PricingClaudeCatalog

from .._litellm_table import claude_entry, per_token

_SAMPLE = Path(__file__).parents[2] / "fixtures" / "litellm" / "anthropic_sample.json"
_FETCHED_AT = datetime(2026, 12, 17, 2, tzinfo=UTC)
_MODEL = "claude-example"
_RATE_NAMES = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")


@pytest.fixture
def table():
    return decode_table(_SAMPLE.read_bytes())


def _build(table, *, base=None, current=None, fetched_at=_FETCHED_AT):
    base = bundled_catalog() if base is None else base
    current = base if current is None else current
    return claude_litellm.build_catalog(table, base=base, current=current, fetched_at=fetched_at)


def _rows(catalog, model=_MODEL):
    return [row for row in catalog.records if row.model == model]


def test_direct_model_maps_each_rate_by_speed_and_inclusive_input_band(table):
    with localcontext() as context:
        context.prec = 2
        catalog, skipped = _build(table)

    assert skipped == {}
    assert catalog.in_use_from == _FETCHED_AT
    rows = _rows(catalog)
    assert all(row.effective_from is None and row.source_url == LITELLM_TABLE_URL for row in rows)
    actual = {
        (row.speed, row.min_input_tokens, row.max_input_tokens): row.rates.model_dump() for row in rows
    }
    expected = {
        ("standard", 0, 100_000): ("2", "10", "2.5", "4", "0.2"),
        ("standard", 100_001, 200_000): ("4", "20", "5", "8", "0.4"),
        ("fast", 0, 100_000): ("2.5", "12.5", "3.125", "5", "0.25"),
        ("fast", 100_001, 200_000): ("5", "25", "6.25", "10", "0.5"),
    }
    assert actual == {key: dict(zip(_RATE_NAMES, map(Decimal, amounts))) for key, amounts in expected.items()}


def test_only_anthropic_direct_chat_and_both_model_spellings_are_mapped(table):
    exact = table[_MODEL]
    dated_name = f"{_MODEL}-20261201"
    table.update({
        dated_name: exact,
        f"anthropic/{_MODEL}": exact,
        "claude-example-bedrock": {**exact, "litellm_provider": "bedrock"},
        "claude-example-embedding": {**exact, "mode": "embedding"},
        "claude-example-openai": {**exact, "litellm_provider": "openai"},
        "metadata": 12,
    })
    catalog, skipped = _build(table)

    assert skipped == {}
    assert {row.model for row in catalog.records if row.source_url == LITELLM_TABLE_URL} == {_MODEL, dated_name}


def test_overlay_keeps_bundled_history_and_unlisted_speeds_and_marks_new_rates(table):
    first, _ = _build(table)
    baseline = first.model_dump(mode="json")
    starts = datetime(2026, 10, 7, tzinfo=UTC)
    for row in baseline["records"]:
        if row["model"] == _MODEL and row["speed"] == "standard":
            row["effective_from"] = starts
    original = next(row for row in _rows(first) if row.speed == "standard" and row.min_input_tokens == 0)
    history = original.model_dump(mode="json")
    history["rates"]["output"] = "1000"
    baseline["records"].append(history)
    baseline["unpriced_models"].append({
        "model": "claude-example-20261201", "reason": "model_not_in_catalog",
        "source_url": history["source_url"], "verified_at": _FETCHED_AT,
    })
    base = PricingClaudeCatalog.model_validate(baseline)

    entry = table[_MODEL]
    del entry["provider_specific_entry"]
    entry["output_cost_per_token"] = Decimal("0.000011")
    table["claude-example-20261201"] = entry
    now = _FETCHED_AT + timedelta(days=1)
    merged, _ = _build(table, base=base, fetched_at=now)

    carried = [row for row in base.records if row.model != _MODEL or row.speed == "fast" or row.effective_from is None]
    assert all(row in merged.records for row in carried)
    refreshed = [row for row in _rows(merged) if row.verified_at == now]
    assert len(refreshed) == 2
    assert all(row.effective_from == starts and row.speed == "standard" for row in refreshed)
    assert next(row for row in refreshed if row.min_input_tokens == 0).rates.output == Decimal("11")
    assert "claude-example-20261201" not in {row.model for row in merged.unpriced_models}


def test_bundled_bands_keep_their_limits_and_sources_and_only_a_changed_price_is_the_tables():
    """Review of release prep (task e48174ca): a refresh replaced each bundled band whole, so a band without
    an input limit took the table's 1000000 and the price list "changed" with no price changing, which moved
    its start of use. Now the same prices publish nothing; a changed price is the table's, and only the price.
    Re-check: the repriced band was sourced to the table, so the next check of the same table took it for a band
    nobody wrote, gave it the table's limit and opened another price list. It keeps its source, and checked
    again it publishes nothing."""
    base = bundled_catalog()
    model = "claude-opus-5"
    listed = [row for row in base.records if row.model == model]
    assert {row.max_input_tokens for row in listed} == {None}  # the fixture's precondition: no written limit
    same = {model: claude_entry(listed, max_input_tokens=1_000_000)}

    confirmed, _ = _build(same)

    assert confirmed.records == [row.model_copy(update={"verified_at": _FETCHED_AT}) if row.model == model else row
                                 for row in base.records]
    assert claude_litellm.publication(confirmed, base) == (None, False)

    repriced, _ = _build({model: {**same[model], "output_cost_per_token": per_token(Decimal(30))}})

    published, changed = claude_litellm.publication(repriced, base)
    assert changed and published is repriced and repriced.in_use_from == _FETCHED_AT
    for was, row in zip(base.records, repriced.records):
        if was.model != model:
            assert row == was
            continue
        assert row.rates.output == {"standard": 30, "fast": 60}[row.speed]
        assert row == was.model_copy(update={"rates": row.rates, "verified_at": _FETCHED_AT})

    table = {model: {**same[model], "output_cost_per_token": per_token(Decimal(30))}}
    for later in (_FETCHED_AT + timedelta(days=1), _FETCHED_AT + timedelta(days=2)):
        again, _ = _build(table, base=repriced, fetched_at=later)
        assert claude_litellm.publication(again, repriced) == (None, False)
        assert again.records == [row.model_copy(update={"verified_at": later}) if row.model == model else row
                                 for row in repriced.records]


def test_absent_cache_fields_stay_null_in_each_speed_instead_of_inheriting_a_price(table):
    base, _ = _build(table)
    entry = table[_MODEL]
    del entry["cache_read_input_token_cost"]
    del entry["cache_creation_input_token_cost_above_1hr_above_100k_tokens"]
    entry["cache_creation_input_token_cost_above_100k_tokens"] = None

    candidate, _ = _build(table, base=base)

    for row in _rows(candidate):
        if row.min_input_tokens == 0:
            assert row.rates.cache_read is None
            assert row.rates.cache_write_1h is not None
        else:
            assert row.rates.cache_write_1h is None
            assert row.rates.cache_write_5m is None
            assert row.rates.cache_read is not None


@pytest.mark.parametrize(("updates", "reason"), [
    ({"input_cost_per_token_above_272k_tokens": "0.000004"}, "other_threshold"),
    ({"max_input_tokens": 100_000}, "contradictory_bands"),
    ({"max_input_tokens": None}, "contradictory_bands"),
], ids=["another-threshold", "empty-long-band", "unbounded-long-band"])
def test_unrepresentable_bands_report_why_the_bundled_rates_stay(table, updates, reason):
    base, _ = _build(table)
    other = "claude-usable"
    usable = dict(table[_MODEL])
    table[other] = usable
    table[_MODEL].update(updates)

    candidate, skipped = _build(table, base=base)

    assert skipped == {_MODEL: reason}
    assert _rows(candidate) == _rows(base)
    assert _rows(candidate, other)
    with pytest.raises(CatalogRejected) as rejected:
        _build({_MODEL: table[_MODEL]}, base=base)
    assert rejected.value.code == "structure"
    assert rejected.value.skipped_models == {_MODEL: reason}


@pytest.mark.parametrize(("key", "invalid"), [
    ("input_cost_per_token", True),
    ("input_cost_per_token", None),
    ("input_cost_per_token", "NaN"),
    ("input_cost_per_token", "invalid fee"),
    ("output_cost_per_token", 0),
    ("output_cost_per_token_above_100k_tokens", None),
    ("cache_read_input_token_cost", "-0.1"),
    ("cache_creation_input_token_cost", "0.0000000000001"),
    ("provider_specific_entry", 2),
    ("provider_specific_entry", {"fast": "-2"}),
    ("provider_specific_entry", {"fast": 0}),
    ("provider_specific_entry", {"fast": False}),
], ids=["bool-rate", "missing-input", "nan", "text", "zero", "missing-long-output", "negative", "sub-picodollar",
        "malformed-options", "negative-fast", "zero-fast", "bool-fast"])
def test_invalid_listed_rates_or_fast_multiplier_reject_the_snapshot(table, key, invalid):
    table[_MODEL][key] = invalid

    with pytest.raises(CatalogRejected) as rejected:
        _build(table)

    assert (rejected.value.code, rejected.value.model) == ("structure", _MODEL)


@pytest.mark.parametrize(("key", "value"), [
    ("output_cost_per_token", "0.000001"),
    ("cache_read_input_token_cost", "0.000003"),
], ids=["output-below-input", "cache-read-above-input"])
def test_order_rejects_a_new_model_with_inconsistent_rates(table, key, value):
    table[_MODEL][key] = value

    with pytest.raises(CatalogRejected) as rejected:
        _build(table)

    assert (rejected.value.code, rejected.value.model) == ("rate_order", _MODEL)


@pytest.mark.parametrize(("old", "new", "accepted"), [
    ("0.000004", "0.000040", True),
    ("0.000040", "0.000004", True),
    ("0.000004", "0.000040000001", False),
    ("0.000040000001", "0.000004", False),
], ids=["tenfold-up", "tenfold-down", "just-over-up", "just-over-down"])
def test_tenfold_check_uses_current_same_band_and_compares_exactly(table, old, new, accepted):
    base = bundled_catalog()
    entry = table[_MODEL]
    del entry["provider_specific_entry"]
    key = "cache_creation_input_token_cost_above_1hr"
    entry[key] = old
    current, _ = _build(table, base=base)
    entry[key] = new

    if accepted:
        _build(table, base=base, current=current)
        return
    with pytest.raises(CatalogRejected) as rejected:
        _build(table, base=base, current=current)
    assert rejected.value.code == "rate_jump"
    assert rejected.value.model == _MODEL
    assert "standard from 0 cache_write_1h" in rejected.value.detail


@pytest.mark.parametrize("adding_band", [True, False], ids=["add", "remove"])
def test_a_new_long_input_boundary_still_checks_previously_covered_requests(table, adding_band):
    entry = table[_MODEL]
    entry["input_cost_per_token_above_100k_tokens"] = "0.0002"
    entry["output_cost_per_token_above_100k_tokens"] = "0.001"
    one_band = {_MODEL: {key: rate for key, rate in entry.items() if "_above_100k_tokens" not in key}}
    before, after = (one_band, table) if adding_band else (table, one_band)
    current, _ = _build(before)
    with pytest.raises(CatalogRejected) as rejected:
        _build(after, current=current)
    assert rejected.value.code == "rate_jump"
    assert rejected.value.model == _MODEL


def test_content_key_uses_rates_and_input_intervals_instead_of_fetch_metadata(table):
    first, _ = _build(table)
    entry = table[_MODEL]
    entry["output_cost_per_token"] = "0.000010000"
    second, _ = _build(table, fetched_at=_FETCHED_AT + timedelta(days=1))
    reversed_second = second.model_copy(update={"records": list(reversed(second.records))})
    assert first.version == f"litellm-2026-12-17-{claude_litellm.content_key(first)[:8]}"
    assert first.version != second.version
    assert claude_litellm.content_key(first) == claude_litellm.content_key(reversed_second)

    entry["max_input_tokens"] = 201_000
    wider, _ = _build(table)
    assert claude_litellm.content_key(wider) != claude_litellm.content_key(first)
    entry["output_cost_per_token"] = "0.000011"
    repriced, _ = _build(table)
    assert claude_litellm.content_key(repriced) != claude_litellm.content_key(wider)
