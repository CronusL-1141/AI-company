"""LiteLLM's price table mapped onto the catalog, merged over the bundled one and checked.

The fixture is a slice of the real table fetched on 2026-12-09, values as published.
"""

import copy
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from aiteam.services import pricing_litellm as litellm
from aiteam.services.pricing import (
    FETCHED_RATE_MARK,
    REPRICED_MARK,
    bundled_catalog,
    catalog_digest,
    content_key,
    rate_verification,
)
from aiteam.types import PricingCatalog

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "litellm" / "model_prices_sample.json"
FETCHED = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


@pytest.fixture
def table():
    return litellm.decode_table(FIXTURE.read_bytes())


def merged_at(base, table, fetched_at):
    return litellm.merge_catalog(base, litellm.map_openai_entries(table, fetched_at=fetched_at).records,
                                 fetched_at=fetched_at)


def by_band(records):
    return {(record.tier, record.min_input_tokens): record for record in records}


def test_tier_suffixes_and_the_long_context_band_become_separate_records(table):
    mapped = litellm.map_openai_entries(table, fetched_at=FETCHED).records
    sol = by_band(mapped["gpt-6.2-sol"])
    assert set(sol) == {(tier, start) for tier in ("standard", "fast", "ultrafast", "batch") for start in (0, 272001)}
    assert (sol["standard", 0].min_input_tokens, sol["standard", 0].max_input_tokens) == (0, 272000)
    assert (sol["standard", 272001].min_input_tokens, sol["standard", 272001].max_input_tokens) == (272001, 922000)
    # "_priority" is Fast, "_ultrafast" Ultrafast, "_batches" Batch; per token becomes per million.
    assert sol["standard", 0].rates.model_dump() == {
        "input": Decimal("2"), "cached_input": Decimal("0.1"), "cache_write": Decimal("2.5"), "output": Decimal("10")}
    assert sol["standard", 272001].rates.input == Decimal("4")
    assert sol["fast", 0].rates.output == Decimal("20")
    assert sol["ultrafast", 0].rates.input == Decimal("6")
    assert sol["batch", 0].rates.cached_input == Decimal("0.05")
    # gpt-5.5 lists Flex, and long-context prices for every tier but Fast.
    assert set(by_band(mapped["gpt-5.5"])) == {
        ("standard", 0), ("standard", 272001), ("fast", 0), ("flex", 0), ("flex", 272001),
        ("batch", 0), ("batch", 272001)}
    # Without long-context prices one record covers the whole listed input.
    (nano,) = (record for record in mapped["gpt-5.4-nano"] if record.tier == "standard")
    assert (nano.min_input_tokens, nano.max_input_tokens) == (0, 272000)
    # A suffix the catalog has no tier for ("_decisions") is not read.
    assert {record.tier for record in mapped["gpt-6-luna"]} == {"standard", "fast", "flex", "batch"}


def test_rates_convert_exactly_and_an_unlisted_cache_write_is_billed_as_input(table):
    mapped = litellm.map_openai_entries(table, fetched_at=FETCHED).records
    for record in mapped["gpt-5.5"]:  # LiteLLM lists no cache write for gpt-5.5
        assert record.rates.cache_write == record.rates.input
        assert "缓存写入按普通输入价计" in record.notes
    rates = by_band(mapped["gpt-5.4-nano"])["batch", 0].rates
    assert (str(rates.input), str(rates.cached_input), str(rates.output)) == ("0.1", "0.01", "0.625")
    sol = by_band(mapped["gpt-6.2-sol"])["standard", 0]
    assert str(sol.rates.cache_write) == "2.5" and "缓存写入按普通输入价计" not in sol.notes
    assert sol.verified_at == FETCHED and sol.source_url == "https://developers.openai.com/api/docs/pricing"
    assert "LiteLLM" in sol.notes


def test_a_fetched_rate_is_told_by_its_mark_not_by_what_its_notes_say(table, monkeypatch):
    """Review of task 79ba5f70: the sentence for people was the marker, so rewording it would have
    turned every stored fetched rate into one verified by a person."""
    written = litellm.map_openai_entries(table, fetched_at=FETCHED).records["gpt-6-luna"]
    monkeypatch.setattr(litellm, "_NOTE_FETCHED", "价格来自 LiteLLM 公共价格表，换一种说法。")
    reworded = litellm.map_openai_entries(table, fetched_at=FETCHED).records["gpt-6-luna"]
    assert {record.notes for record in written}.isdisjoint(record.notes for record in reworded)
    assert all(record.notes.startswith(FETCHED_RATE_MARK + " ") for record in written + reworded)
    assert {rate_verification(record) for record in written + reworded} == {"fetched"}


@pytest.mark.parametrize("notes, verification", [
    ("费率取自 LiteLLM 公共价格表（BerriAI/litellm 的 model_prices_and_context_window.json），未经人工核对。"
     " LiteLLM 未列缓存写入价；按 LiteLLM 的计价规则，缓存写入按普通输入价计。", "fetched"),
    ("[aiteam:fetched:litellm:v2] 后来的版本换了标记的版本。", "fetched"),
    ("官方定价页核对；本条曾与 [aiteam:fetched:litellm:v1] 的拉取结果对照。", "manual"),
    ("费率取自 LiteLLM 公共价格表，经人工核对。", "manual"),
], ids=["sentence-before-the-mark", "a-later-marks-version", "mark-not-at-the-start", "like-the-sentence"])
def test_how_notes_read(notes, verification):
    """Bundled rates read manual: test_pricing_sample_compat checks each of them."""
    record = bundled_catalog().records[0].model_copy(update={"notes": notes})
    assert rate_verification(record) == verification


def test_only_unprefixed_openai_chat_entries_are_mapped(table):
    mapped = litellm.map_openai_entries(table, fetched_at=FETCHED).records
    # Embeddings, other providers, prefixed keys and sample_spec are left out.
    assert set(mapped) == {"gpt-6.2-sol", "gpt-5.5", "gpt-5.4-nano", "gpt-6-luna", "gpt-5.6"}


def test_an_input_band_the_catalog_cannot_represent_skips_the_model(table):
    table = copy.deepcopy(table)
    table["gpt-6-luna"]["input_cost_per_token_above_128k_tokens"] = Decimal("1e-06")
    mapped = litellm.map_openai_entries(table, fetched_at=FETCHED)
    assert "gpt-6-luna" not in mapped.records and "gpt-6.2-sol" in mapped.records
    assert mapped.skipped_models == {"gpt-6-luna": "other_threshold"}


@pytest.mark.parametrize("limit", [272000, 128000, None, "922000"], ids=["at-threshold", "below", "absent", "text"])
def test_long_context_rates_without_a_limit_above_the_threshold_skip_the_model(table, limit):
    """Review finding 6: the long band became 272001 tokens and up, without end, and passed every check."""
    table = copy.deepcopy(table)
    table["gpt-6.2-sol"]["max_input_tokens"] = limit
    if limit is None:
        del table["gpt-6.2-sol"]["max_input_tokens"]
    mapped = litellm.map_openai_entries(table, fetched_at=FETCHED)
    assert "gpt-6.2-sol" not in mapped.records and mapped.skipped_models == {"gpt-6.2-sol": "contradictory_bands"}
    built, skipped_models = litellm.build_catalog(table, base=bundled_catalog(), current=bundled_catalog(),
                                                  fetched_at=FETCHED)
    assert skipped_models == {"gpt-6.2-sol": "contradictory_bands"}
    assert [record for record in built.records if record.model == "gpt-6.2-sol"] == [
        record for record in bundled_catalog().records if record.model == "gpt-6.2-sol"]  # the bundled ones stay
    # Every long band the catalog takes ends where the model's input does.
    assert all(record.max_input_tokens is not None for record in built.records if record.min_input_tokens > 0)


@pytest.mark.parametrize("raw", [
    b'{"gpt-5.5": {"input_cost_per_token": 5e-06, "input_cost_per_token": 5e-07}}',
    b'{"gpt-5.5": {"mode": "chat"}, "gpt-5.5": {"mode": "chat"}}',
], ids=["repeated-rate", "repeated-model"])
def test_a_repeated_key_rejects_the_table(raw):
    """Review finding 6: the last of the repeated values was taken silently."""
    with pytest.raises(litellm.CatalogRejected) as raised:
        litellm.decode_table(raw)
    assert (raised.value.code, raised.value.detail) == ("structure", "the table repeats a key")


def test_a_rate_with_more_than_28_significant_digits_converts_exactly(table):
    """Review finding 6: per token times a million ran in the 28-digit context and rounded."""
    published = "0.0000012345678901234567890123456789"  # 29 significant digits per token
    raw = FIXTURE.read_text().replace('"input_cost_per_token": 2e-06,', f'"input_cost_per_token": {published},', 1)
    assert raw != FIXTURE.read_text()
    mapped = litellm.map_openai_entries(litellm.decode_table(raw), fetched_at=FETCHED).records
    rate = by_band(mapped["gpt-6.2-sol"])["standard", 0].rates.input
    assert str(rate) == "1.2345678901234567890123456789"  # all 29 digits; rounded, it ended in ...45679


def test_merge_overlays_band_by_band_and_keeps_the_bundled_aliases_unpriced_and_speed_modes(table):
    base = bundled_catalog()
    merged = merged_at(base, table, FETCHED)
    PricingCatalog.model_validate(merged.model_dump(mode="json"))
    listed = by_band(record for records in litellm.map_openai_entries(table, fetched_at=FETCHED).records.values()
                     for record in records if record.model != "gpt-5.6")
    for record in merged.records:
        if record.model == "gpt-6-luna":  # new to the catalog: the table's, marked fetched
            assert record.verified_at == FETCHED and rate_verification(record) == "fetched"
        elif record.model in {"gpt-6.2-sol", "gpt-5.5", "gpt-5.4-nano"}:  # the slice confirms the bundled rates
            (kept,) = (band for band in base.records if (band.model, band.tier, band.min_input_tokens)
                       == (record.model, record.tier, record.min_input_tokens))
            assert record == kept.model_copy(update={"verified_at": FETCHED})
        else:  # e.g. codex-mini-latest, absent from LiteLLM: the bundled record stays
            assert record in base.records
    assert {record.model for record in merged.records} == {record.model for record in base.records} | {"gpt-6-luna"}
    assert all((record.tier, record.min_input_tokens) in listed for record in merged.records
               if record.model in {"gpt-6.2-sol", "gpt-5.5", "gpt-5.4-nano"})
    assert merged.aliases == base.aliases and merged.aliases["gpt-5.6"] == "gpt-5.6-sol"
    assert "gpt-5.6" not in {record.model for record in merged.records}  # named like an alias: the alias routes it
    assert merged.unpriced_models == base.unpriced_models and merged.speed_modes == base.speed_modes
    assert re.fullmatch(r"litellm-2026-12-10-[0-9a-f]{8}", merged.version) and merged.verified_at == FETCHED


def _sol_bands(catalog, tier):
    return [record for record in catalog.records if (record.model, record.tier) == ("gpt-6.2-sol", tier)]


def test_a_repriced_band_takes_the_tables_rates_and_keeps_what_a_person_wrote(table):
    """Review of release prep (task e48174ca): a refresh replaced each model whole, so the Ultrafast
    cut-off, the 922000 input limit from the model page, the source and the notes went with it."""
    base = bundled_catalog()
    table = copy.deepcopy(table)
    table["gpt-6.2-sol"]["output_cost_per_token_ultrafast"] = Decimal("3.6e-05")  # 30 -> 36 per million
    table["gpt-6.2-sol"]["max_input_tokens"] = 1_050_000
    merged = merged_at(base, table, FETCHED)

    short, long = _sol_bands(merged, "ultrafast")
    was_short, was_long = _sol_bands(base, "ultrafast")
    assert was_short.effective_until is not None and was_long.max_input_tokens == 922000  # what a person wrote
    assert short.rates.output == Decimal(36) and short.verified_at == FETCHED
    assert rate_verification(short) == "fetched" and short.notes == f"{REPRICED_MARK} {was_short.notes}"
    assert short.model_copy(update={"rates": was_short.rates, "notes": was_short.notes, "verified_at":
                                    was_short.verified_at}) == was_short
    assert long == was_long.model_copy(update={"verified_at": FETCHED})  # confirmed: checked now, as written
    assert [record for record in merged.records if record.model != "gpt-6.2-sol" or record.tier != "ultrafast"
            ] == [record for record in merged_at(base, merged_table(), FETCHED).records
                  if record.model != "gpt-6.2-sol" or record.tier != "ultrafast"]


def test_a_repriced_band_keeps_what_a_person_wrote_on_every_later_check(table):
    """Re-check of release prep (task e48174ca): the repriced band's mark was read as "nobody wrote this
    band", so the next check of the same table took the table's limit (1050000 for 922000) and dropped
    the Ultrafast cut-off. Checked again, and repriced again, the band stays the person's but for its
    rates, with the person's notes after one mark."""
    base = bundled_catalog()
    table = copy.deepcopy(table)
    table["gpt-6.2-sol"]["max_input_tokens"] = 1_050_000
    table["gpt-6.2-sol"]["output_cost_per_token_ultrafast"] = Decimal("3.6e-05")  # 30 -> 36 per million
    table["gpt-6.2-sol"]["output_cost_per_token_above_272k_tokens_ultrafast"] = Decimal("5.4e-05")  # 45 -> 54
    once = merged_at(base, table, FETCHED)
    again = merged_at(once, table, datetime(2026, 12, 11, tzinfo=UTC))
    table["gpt-6.2-sol"]["output_cost_per_token_ultrafast"] = Decimal("3.7e-05")
    repriced_again = merged_at(again, table, datetime(2026, 12, 12, tzinfo=UTC))

    for was, now in zip(_sol_bands(base, "ultrafast"), _sol_bands(again, "ultrafast"), strict=True):
        assert was.effective_until is not None  # what a person wrote: a cut-off, the 922000 limit
        assert now.model_copy(update={"rates": was.rates, "notes": was.notes, "verified_at": was.verified_at}) == was
        assert now.notes == f"{REPRICED_MARK} {was.notes}" and now.rates == next(
            band for band in _sol_bands(once, "ultrafast") if band.min_input_tokens == was.min_input_tokens).rates
    assert content_key(again) == content_key(once)  # the same prices: the version stays (publication)
    short, _ = _sol_bands(repriced_again, "ultrafast")
    was_short, _ = _sol_bands(base, "ultrafast")
    assert short.rates.output == Decimal(37) and short.notes == f"{REPRICED_MARK} {was_short.notes}"
    assert short.effective_until == was_short.effective_until


@pytest.mark.parametrize("notes, whole", [
    (f"{FETCHED_RATE_MARK} 费率取自 LiteLLM 公共价格表。", True),
    ("费率取自 LiteLLM 公共价格表（BerriAI/litellm 的 model_prices_and_context_window.json），未经人工核对。", True),
    (f"{REPRICED_MARK} 官方定价页核对。", False),
    ("[aiteam:fetched:litellm:v2] 后来的版本写的标记。", False),
    ("官方定价页核对。", False),
], ids=["table-band", "sentence-before-the-mark", "repriced", "unknown-mark", "person"])
def test_only_a_band_the_table_wrote_whole_takes_the_tables_fields(table, notes, whole):
    """An unknown mark keeps the band's fields: dropping what a person wrote cannot be undone."""
    base = bundled_catalog()
    (kept,) = (band for band in _sol_bands(base, "ultrafast") if band.min_input_tokens == 0)
    table = copy.deepcopy(table)
    table["gpt-6.2-sol"]["max_input_tokens"] = 1_050_000
    marked = base.model_copy(update={"records": [band.model_copy(update={"notes": notes}) if band == kept else band
                                                 for band in base.records]})
    (band,) = (band for band in _sol_bands(merged_at(marked, table, FETCHED), "ultrafast")
               if band.min_input_tokens == 0)
    assert (band.effective_until is None) == whole and (band.notes == notes) == (not whole)


def merged_table():
    return litellm.decode_table(FIXTURE.read_bytes())


def test_a_tier_the_table_splits_otherwise_is_the_tables_and_one_it_does_not_list_stays(table):
    """Bands that cannot be laid one on one (the table drops the long-context band) are the table's whole,
    in the tier's place; a tier the table does not list (Batch here) keeps the bundled bands."""
    base = bundled_catalog()
    table = copy.deepcopy(table)
    sol = table["gpt-6.2-sol"]
    for key in [key for key in sol if "_above_272k_tokens" in key and "_priority" in key]:
        del sol[key]
    for key in [key for key in sol if key.endswith("_batches")]:
        del sol[key]
    merged = merged_at(base, table, FETCHED)

    (fast,) = _sol_bands(merged, "fast")
    assert (fast.min_input_tokens, fast.max_input_tokens) == (0, 272000) and rate_verification(fast) == "fetched"
    assert _sol_bands(merged, "batch") == _sol_bands(base, "batch")
    positions = [record.tier for record in merged.records if record.model == "gpt-6.2-sol"]
    assert positions == [tier for tier in dict.fromkeys(record.tier for record in base.records
                                                        if record.model == "gpt-6.2-sol")
                         for _ in range(1 if tier == "fast" else 2)]


def test_a_model_the_table_prices_leaves_the_unpriced_list(table):
    base = bundled_catalog()
    (spark,) = base.unpriced_models
    table = {**table, spark.model: table["gpt-5.4-nano"]}
    merged = merged_at(base, table, FETCHED)
    assert merged.unpriced_models == [] and any(record.model == spark.model for record in merged.records)


def test_the_version_names_the_content_not_the_fetch_time(table):
    base = bundled_catalog()
    first = merged_at(base, table, FETCHED)
    later = datetime(2026, 12, 10, 9, tzinfo=UTC)
    second = merged_at(base, table, later)
    assert first.version == second.version and content_key(first) == content_key(second)
    assert catalog_digest(first) != catalog_digest(second)  # verification times differ: another catalog


def test_build_accepts_the_real_slice_against_the_bundled_catalog(table):
    base = bundled_catalog()
    built, skipped_models = litellm.build_catalog(table, base=base, current=base, fetched_at=FETCHED)
    assert built.version.startswith("litellm-") and skipped_models == {}
    assert {rate_verification(record) for record in built.records if record.model == "gpt-6-luna"} == {"fetched"}


@pytest.mark.parametrize("factor, accepted", [("10", True), ("10.01", False)], ids=["ten-times", "over-ten"])
def test_a_rate_moving_more_than_ten_times_is_rejected(table, factor, accepted):
    base = bundled_catalog()
    table = copy.deepcopy(table)
    table["gpt-6.2-sol"]["output_cost_per_token"] *= Decimal(factor)  # 10.00 -> 100.00 or 100.10 per million
    table["gpt-6.2-sol"]["output_cost_per_token_above_272k_tokens"] *= Decimal(factor)
    table["gpt-6.2-sol"]["output_cost_per_token_priority"] *= Decimal(factor)
    if accepted:
        litellm.build_catalog(table, base=base, current=base, fetched_at=FETCHED)
        return
    with pytest.raises(litellm.CatalogRejected) as raised:
        litellm.build_catalog(table, base=base, current=base, fetched_at=FETCHED)
    assert raised.value.code == "rate_jump" and "gpt-6.2-sol standard from 0 output" in raised.value.detail


def test_a_rate_moving_from_zero_is_rejected(table):
    base = bundled_catalog()
    current = base.model_copy(update={"records": [
        record.model_copy(update={"rates": record.rates.model_copy(update={"cached_input": Decimal(0)})})
        if (record.model, record.tier, record.min_input_tokens) == ("gpt-5.5", "batch", 0) else record
        for record in base.records]})
    with pytest.raises(litellm.CatalogRejected) as raised:
        litellm.build_catalog(table, base=base, current=current, fetched_at=FETCHED)
    assert raised.value.code == "rate_jump" and "cached_input 0 -> 0.25" in raised.value.detail


def with_rate(catalog, name, value):
    """``catalog`` with gpt-5.5's standard short-context ``name`` rate set to ``value``."""
    return catalog.model_copy(update={"records": [
        record.model_copy(update={"rates": record.rates.model_copy(update={name: Decimal(value)})})
        if (record.model, record.tier, record.min_input_tokens) == ("gpt-5.5", "standard", 0) else record
        for record in catalog.records]})


@pytest.mark.parametrize("was, now, accepted", [
    # Tenfold of a 31-digit rate: rounded to 28 digits the bound fell below it, and this was rejected.
    ("1.000000000000000000000000000001", "10.00000000000000000000000000001", True),
    ("10.00000000000000000000000000001", "1.000000000000000000000000000001", True),
    # Just over tenfold: rounded up, the bound rose above it, and this was accepted.
    ("1.0000000000000000000000000009", "10.0000000000000000000000000091", False),
], ids=["exactly-tenfold", "exactly-a-tenth", "just-over-tenfold"])
def test_the_tenfold_bound_holds_exactly_at_any_precision(was, now, accepted):
    """Review of task 79ba5f70: the bound was multiplied out in a 28-digit context."""
    base = bundled_catalog()
    current, candidate = with_rate(base, "output", was), with_rate(base, "output", now)
    if accepted:
        litellm.check_rate_moves(candidate, current)
        return
    with pytest.raises(litellm.CatalogRejected) as raised:
        litellm.check_rate_moves(candidate, current)
    assert (raised.value.code, raised.value.model) == ("rate_jump", "gpt-5.5")


def test_output_below_input_is_rejected(table):
    table = copy.deepcopy(table)
    table["gpt-6-luna"]["output_cost_per_token_flex"] = Decimal("1e-09")
    with pytest.raises(litellm.CatalogRejected) as raised:
        litellm.build_catalog(table, base=bundled_catalog(), current=bundled_catalog(), fetched_at=FETCHED)
    assert raised.value.code == "rate_order" and raised.value.detail == "gpt-6-luna flex from 0"


@pytest.mark.parametrize("damage", ["no_chat_model", "rate_text", "negative_rate", "not_an_object"])
def test_a_malformed_table_is_rejected_as_structure(table, damage):
    table = copy.deepcopy(table)
    if damage == "no_chat_model":
        table = {key: value for key, value in table.items() if value.get("mode") not in ("chat", "responses")}
    elif damage == "rate_text":
        table["gpt-5.5"]["input_cost_per_token"] = "five dollars"
    elif damage == "negative_rate":
        table["gpt-5.5"]["output_cost_per_token"] = Decimal("-1e-06")
    with pytest.raises(litellm.CatalogRejected) as raised:
        if damage == "not_an_object":
            litellm.decode_table(b"[]")
        litellm.build_catalog(table, base=bundled_catalog(), current=bundled_catalog(), fetched_at=FETCHED)
    assert raised.value.code == "structure"
    if damage in ("rate_text", "negative_rate"):
        assert raised.value.detail.startswith("gpt-5.5: ")
