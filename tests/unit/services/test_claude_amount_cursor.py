"""One pass over a Claude transcript, through both full and incremental entry points."""

from __future__ import annotations

import json

import pytest

from aiteam.services.token_attribution import TranscriptUsageCursor, parse_transcript_usage


def line(request, *, model="claude-sonnet-5-5", at="2026-10-06T23:59:55Z",
         speed="standard", inputs=1, outputs=2, reads=10, short=3, long=4):
    return json.dumps({
        "type": "assistant", "requestId": request, "timestamp": at,
        "message": {"model": model, "usage": {
            "speed": speed, "service_tier": "standard", "input_tokens": inputs, "output_tokens": outputs,
            "cache_read_input_tokens": reads, "cache_creation_input_tokens": short + long,
            "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long},
        }},
    }) + "\n"


def charges(result):
    from aiteam.services.usage_buckets import as_claude_buckets

    rows, prices = as_claude_buckets(result["buckets"])
    assert sum(row.requests for row in rows) + result["unbucketed_requests"] == result["api_calls"]
    return [(p.amount_pico_usd, p.priced_requests) for _, p in sorted(prices.items())]


def test_a_streamed_request_replaces_its_charge_across_a_rate_change(tmp_path):
    # Given its first priced snapshot fell in the last quarter before the change.
    path = tmp_path / "session.jsonl"
    path.write_text(line("a"))
    cursor = TranscriptUsageCursor()
    assert charges(cursor.advance(path)) == [(47_500_000, 1)]

    # When a later snapshot revises it and a new request lands after the cutover.
    with path.open("a") as out:
        out.write(line("a", at="2026-10-07T00:00:04Z", outputs=5))
        out.write(line("b", at="2026-10-07T00:00:05Z"))

    # Then the revised amount still uses the first quarter's rate, exactly once.
    final = cursor.advance(path)
    assert final == parse_transcript_usage(path)
    assert charges(final) == [(77_500_000, 1), (46_500_000, 1)]


def test_haiku_prices_each_request_before_combining_the_quarter(tmp_path):
    path = tmp_path / "haiku.jsonl"
    # The first two regular requests jointly exceed the threshold. The third
    # crosses it by itself, so only that request pays the long-input rate.
    path.write_text("".join(
        line(str(i), model="claude-haiku-5-5", inputs=n, outputs=0, reads=0, short=0, long=0)
        for i, n in enumerate((60_000, 60_000, 100_001))
    ))
    result = parse_transcript_usage(path)
    assert result["input_tokens"] == 220_001
    assert charges(result) == [(120_000 * 100_000 + 100_001 * 500_000, 3)]


def test_incomplete_usage_can_gain_and_lose_a_price_without_adding_a_request(tmp_path):
    path = tmp_path / "stream.jsonl"
    cursor = TranscriptUsageCursor()
    path.write_text(line("a", speed=None) + line("b", inputs=0, outputs=0, reads=0, short=0, long=0))
    assert charges(cursor.advance(path)) == [(0, 1)]
    with path.open("a") as out:
        out.write(line("a"))
    assert charges(cursor.advance(path)) == [(47_500_000, 2)]
    # Missing the split and speed on the latest snapshots invalidates the
    # previous prices without turning these two requests into new facts.
    incomplete = json.loads(line("a"))
    del incomplete["message"]["usage"]["cache_creation"]
    with path.open("a") as out:
        out.write(json.dumps(incomplete) + "\n")
        out.write(line("b", speed=None, inputs=0, outputs=0, reads=0, short=0, long=0))
    result = cursor.advance(path)
    assert result == parse_transcript_usage(path)
    assert (result["api_calls"], result["cache_creation_tokens"]) == (2, 7)
    assert charges(result) == [(None, 0)]


@pytest.mark.parametrize("field", ["cache_read_input_tokens", "input_tokens", "cache_creation_input_tokens"])
def test_a_missing_layer_does_not_turn_into_a_free_charge(tmp_path, field):
    row = json.loads(line("a", inputs=0, outputs=0, reads=0, short=0, long=0))
    del row["message"]["usage"][field]
    path = tmp_path / "partial.jsonl"
    path.write_text(json.dumps(row) + "\n")
    result = parse_transcript_usage(path)
    assert result["total_tokens"] == 0
    assert charges(result) == [(None, 0)]


@pytest.mark.parametrize(
    "tail", [(None, 1), (123, 0), (0, 2), (-1, 1), (0, -1), (0,)],
    ids=["missing-amount", "missing-count", "over-count", "negative-amount", "negative-count", "short-row"],
)
def test_measurement_boundary_rejects_a_charge_that_cannot_describe_the_usage(tail):
    from aiteam.services.usage_buckets import as_claude_buckets

    with pytest.raises(ValueError):
        as_claude_buckets([(900, "claude-haiku-5-5", "standard", 1, 0, 0, 0, 1, *tail)])


def test_unidentified_streaming_rows_count_usage_but_do_not_invent_two_charges(tmp_path):
    path = tmp_path / "unknown-request.jsonl"
    path.write_text(line(None, outputs=2) + line(None, outputs=5))
    result = parse_transcript_usage(path)
    # Preserve the established byte-offset fallback for the usage ledger.
    assert (result["api_calls"], result["output_tokens"]) == (2, 7)
    assert charges(result) == [(None, 0)]
