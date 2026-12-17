"""Claude API equivalents, independent of Codex service tiers and stored catalogs."""

import json
from datetime import datetime
from decimal import Decimal, localcontext
from urllib.parse import urlsplit

import pytest

from aiteam.services import claude_pricing
from aiteam.types import PricingClaudeQuote, PricingClaudeRequest


def test_published_model_speed_and_prompt_intervals():
    # USD per million tokens, in the order used by the official model pages.
    expected = {
        ("claude-opus-5-5", "standard", 0, None): "4 20 5 8 0.20",
        ("claude-opus-5-5", "fast", 0, None): "8 40 10 16 0.40",
        ("claude-fable-5-2", "standard", 0, None): "8 40 10 16 0.20",
        ("claude-fable-5-2", "fast", 0, None): "16 80 20 32 0.40",
        ("claude-sonnet-5-5", "standard", 0, None): "2 10 2.50 4 0.10",
        ("claude-fable-5-1", "standard", 0, None): "10 50 12.50 20 0.25",
        ("claude-haiku-5-5", "standard", 0, 100_000): "0.10 0.50 0.125 0.20 0.01",
        ("claude-haiku-5-5", "standard", 100_001, None): "0.50 2.50 0.625 1 0.05",
        ("claude-opus-5", "standard", 0, None): "5 25 6.25 10 0.50",
        ("claude-opus-5", "fast", 0, None): "10 50 12.50 20 1",
    }
    catalog = claude_pricing.bundled_catalog()
    assert catalog.currency == "USD"
    assert [entry.model for entry in catalog.unpriced_models] == ["claude-opus-5.5"]
    for entry in (*catalog.records, *catalog.unpriced_models):
        url = urlsplit(entry.source_url)
        assert url.scheme == "https" and url.netloc == "platform.claude.com"
        assert entry.verified_at.utcoffset() is not None
    historical = [row for row in catalog.records if row.model == "claude-sonnet-5-5" and row.effective_from is None]
    assert len(historical) == 1
    assert historical[0].rates.cache_read == Decimal("0.20")
    for record in catalog.records:
        if record in historical:
            continue
        prices = expected.pop((record.model, record.speed, record.min_input_tokens, record.max_input_tokens))
        rates = record.rates
        assert (rates.input, rates.output, rates.cache_write_5m, rates.cache_write_1h, rates.cache_read) == tuple(
            map(Decimal, prices.split())
        )
    assert not expected


@pytest.fixture
def data():
    return claude_pricing.bundled_catalog().model_dump(mode="json")


@pytest.mark.parametrize(("field", "value"), [("cache_write_1h", 0.2), ("cache_read", "0.0000001")])
def test_rates_reject_floats_and_fractional_picodollars(data, field, value):
    data["records"][0]["rates"][field] = value
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps(data))


def test_one_picodollar_is_exact_even_with_trailing_zeroes(data):
    record = data["records"][0]
    record["rates"]["input"] = "0.0000010"
    request = PricingClaudeRequest(
        model=record["model"], speed=record["speed"], input_tokens=1, output_tokens=0,
        cache_read_input_tokens=0, cache_creation_input_tokens=0,
    )
    quote = claude_pricing.quote_request(request, claude_pricing.parse_catalog(json.dumps(data)))
    assert quote.amount_pico_usd == 1


@pytest.mark.parametrize(("section", "field", "value"), [
    ("records", "source_url", "https://platform.claude.com.example.org/pricing"),
    ("records", "source_url", "https://guest@platform.claude.com/pricing"),
    ("unpriced_models", "source_url", "http://platform.claude.com/docs"),
    ("records", "verified_at", "2026-12-16T07:15:00"),
    ("unpriced_models", "model", "claude-opus-5-5"),
])
def test_catalog_requires_verified_sources_and_unambiguous_models(data, section, field, value):
    data[section][0][field] = value
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps(data))


def test_intervals_cannot_be_inverted_or_overlap_at_the_boundary(data):
    record = data["records"][0]
    record.update(min_input_tokens=11, max_input_tokens=10)
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps(data))
    record["min_input_tokens"] = 0
    data["records"].append({**record, "min_input_tokens": 10, "max_input_tokens": None})
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps(data))


def test_catalog_rejects_a_repeated_unpriced_model(data):
    data["unpriced_models"].append(data["unpriced_models"][0])
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps(data))


def test_catalog_rejects_a_boolean_schema_version_and_duplicate_keys(data):
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog(json.dumps({**data, "schema_version": True}))
    with pytest.raises(ValueError):
        claude_pricing.parse_catalog('{"currency":"USD",' + json.dumps(data)[1:])


def _quote(**overrides):
    request = PricingClaudeRequest.model_validate({
        "model": "claude-opus-5-5", "speed": "standard",
        "input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": 11,
        "cache_creation_input_tokens": 30, "ephemeral_5m_input_tokens": 13, "ephemeral_1h_input_tokens": 17,
        **overrides,
    })
    return claude_pricing.quote_request(request, claude_pricing.bundled_catalog())


def test_ordinary_input_and_both_retention_times_are_charged_once():
    # 3 × 4 + 7 × 20 + 11 × 0.20 + 13 × 5 + 17 × 8 = 355.2 millionths of a dollar.
    quote = _quote()
    assert quote.amount_pico_usd == 355_200_000
    assert quote.reason is None and quote.rate_record.model == "claude-opus-5-5"


@pytest.mark.parametrize(("fields", "reason"), [
    ({"model": "claude-opus-5.5"}, "model_id_unverified"),
    ({"model": "claude-opus-5.5", "speed": None}, "model_id_unverified"),
    ({"model": "claude-opus-5-5-20261001"}, "model_not_in_catalog"),
    ({"model": None}, "model_not_in_catalog"),
    ({"model": "claude-sonnet-5-5", "speed": "fast"}, "speed_not_in_catalog"),
    ({"model": "claude-fable-5-1", "speed": "fast"}, "speed_not_in_catalog"),
    ({"speed": "priority"}, "speed_not_in_catalog"),
    ({"speed": None, "service_tier": "standard"}, "speed_missing"),
    ({"service_tier": "batch"}, "service_tier_not_in_catalog"),
    ({"cache_creation_input_tokens": 31}, "cache_creation_mismatch"),
    ({"ephemeral_5m_input_tokens": None}, "cache_duration_missing"),
    ({"ephemeral_1h_input_tokens": None}, "cache_duration_missing"),
    ({"cache_creation_input_tokens": 0, "ephemeral_5m_input_tokens": None}, "cache_creation_mismatch"),
])
def test_incomplete_evidence_has_a_reason_and_no_amount(fields, reason):
    result = _quote(**fields)
    assert result.amount_pico_usd is None and result.rate_record is None
    assert result.reason == reason


def test_a_missing_cache_rate_only_blocks_usage_of_that_layer(data):
    record = data["records"][0]
    record["rates"]["cache_write_1h"] = None
    record["source_url"] = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
    catalog = claude_pricing.parse_catalog(json.dumps(data))
    request = PricingClaudeRequest(
        model=record["model"], speed="standard", input_tokens=1, output_tokens=0,
        cache_read_input_tokens=0, cache_creation_input_tokens=1,
        ephemeral_5m_input_tokens=1, ephemeral_1h_input_tokens=0,
    )
    assert claude_pricing.quote_request(request, catalog).amount_pico_usd == 22_500_000
    long_write = request.model_copy(update={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1})
    assert claude_pricing.quote_request(long_write, catalog).reason == "cache_rate_missing"


def test_measured_zero_does_not_require_a_write_duration():
    request = PricingClaudeRequest(
        model="claude-opus-5-5", speed="standard", input_tokens=0, output_tokens=0,
        cache_read_input_tokens=0, cache_creation_input_tokens=0,
    )
    result = claude_pricing.quote_request(request, claude_pricing.bundled_catalog())
    assert result.amount_pico_usd == 0 and result.reason is None


def test_haiku_uses_all_prompt_layers_but_not_output_and_reprices_the_whole_request():
    tokens = {"model": "claude-haiku-5-5", "input_tokens": 10, "output_tokens": 1_000}
    # The other 30 tokens in the prompt are writes with both retention times.
    short = _quote(**tokens, cache_read_input_tokens=99_960)
    long = _quote(**tokens, cache_read_input_tokens=99_961)
    assert short.amount_pico_usd == 1_505_625_000
    assert long.amount_pico_usd == 7_528_175_000
    assert short.rate_record.max_input_tokens == 100_000
    assert long.rate_record.min_input_tokens == 100_001
    assert _quote(**tokens, cache_read_input_tokens=99_960) == short


@pytest.mark.parametrize(("model", "amount"), [
    ("claude-opus-5-5", 1_600_710_400_000),
    ("claude-fable-5-2", 3_201_416_400_000),
    ("claude-opus-5", 2_000_893_500_000),
])
def test_fast_speed_has_its_own_cache_rates_even_above_200k(model, amount):
    quote = _quote(model=model, speed="fast", service_tier="standard", input_tokens=200_003)
    assert quote.amount_pico_usd == amount and quote.rate_record.speed == "fast"


def test_missing_long_interval_does_not_fall_back_to_the_short_rate(data):
    data["records"] = [row for row in data["records"] if row["min_input_tokens"] == 0]
    catalog = claude_pricing.parse_catalog(json.dumps(data))
    request = PricingClaudeRequest(
        model="claude-haiku-5-5", speed="standard", input_tokens=1, output_tokens=0,
        cache_read_input_tokens=100_000, cache_creation_input_tokens=0,
    )
    assert claude_pricing.quote_request(request, catalog).reason == "input_interval_not_in_catalog"


@pytest.mark.parametrize("value", [True, -1, 1.0, "1"])
@pytest.mark.parametrize("counter", [
    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens",
])
def test_request_counters_are_strict_nonnegative_integers(counter, value):
    with pytest.raises(ValueError):
        _quote(**{counter: value})


def test_amount_is_exact_and_never_a_float():
    with localcontext() as context:
        context.prec = 2
        quote = _quote(input_tokens=999_903)
    assert type(quote.amount_pico_usd) is int
    assert quote.amount_pico_usd == 3_999_955_200_000
    with pytest.raises(ValueError):
        PricingClaudeQuote(amount_pico_usd=1.0, rate_record=quote.rate_record)


def test_typed_quote_selects_the_historical_rate_record_and_keeps_latest_default():
    boundary = int(datetime.fromisoformat("2026-10-07T00:00:00Z").timestamp())
    tokens = {"model": "claude-sonnet-5-5", "cache_read_input_tokens": 1_000}

    before = _quote(**tokens, bucket_epoch=boundary - 900)
    after = _quote(**tokens, bucket_epoch=boundary, service_tier="")
    latest = _quote(**tokens)

    assert before.amount_pico_usd == 376_500_000
    assert before.rate_record.rates.cache_read == Decimal("0.20")
    assert after == latest
    assert after.amount_pico_usd == 276_500_000
    assert after.rate_record.effective_from == datetime.fromisoformat("2026-10-07T00:00:00Z")


def test_missing_interval_in_a_new_period_does_not_fall_back_to_the_previous_period(data):
    short = next(row for row in data["records"] if row["model"] == "claude-haiku-5-5" and row["max_input_tokens"])
    data["records"].append({**short, "effective_from": "2026-12-01T00:00:00Z"})
    catalog = claude_pricing.parse_catalog(json.dumps(data))
    request = PricingClaudeRequest(
        model="claude-haiku-5-5", speed="standard", input_tokens=1, output_tokens=0,
        cache_read_input_tokens=100_000, cache_creation_input_tokens=0,
    )
    result = claude_pricing.quote_request(request, catalog)
    assert result.amount_pico_usd is None
    assert result.reason == "input_interval_not_in_catalog"
