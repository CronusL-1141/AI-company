"""Offline Claude pricing through the same entry used when replaying transcripts."""

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

import aiteam
from aiteam.services.claude_tariff import TariffHistory, first_catalog

_CHANGE = int(datetime.fromisoformat("2026-10-07T00:00:00Z").timestamp())
_SUPPORTED_DATE = int(datetime.fromisoformat("2026-12-16T00:00:00Z").timestamp())


@pytest.fixture
def prices():
    return TariffHistory([])


def test_sonnet_cache_read_price_changes_at_the_published_boundary(prices):
    layers = (3, 7, 30, 1_000)
    previous_bucket = (_CHANGE - 900, "claude-sonnet-5-5", "standard")
    first_new_bucket = (_CHANGE, "claude-sonnet-5-5", "standard")

    assert prices.amount(_CHANGE - 0.001, previous_bucket, layers, "standard", 13, 17) == 376_500_000
    assert prices.amount(_CHANGE, first_new_bucket, layers, "standard", 13, 17) == 276_500_000


def test_earlier_requests_use_the_earliest_known_rates(prices):
    early = (1_700_000_100, "claude-sonnet-5-5", "")
    assert prices.amount(early[0], early, (0, 0, 0, 1_000), "standard", None, None) == 200_000_000


@pytest.mark.parametrize(("model", "speed", "expected"), [
    ("claude-opus-5-5", "standard", 355_200_000),
    ("claude-opus-5-5", "fast", 710_400_000),
    ("claude-fable-5-2", "fast", 1_416_400_000),
])
def test_speed_and_cache_durations_apply_to_each_request(prices, model, speed, expected):
    key = (_SUPPORTED_DATE, model, "")
    assert prices.amount(_SUPPORTED_DATE, key, (3, 7, 30, 11), speed, 13, 17) == expected


def test_haiku_charges_the_whole_request_at_the_full_prompt_interval(prices):
    key = (_SUPPORTED_DATE, "claude-haiku-5-5", "standard")
    assert prices.amount(_SUPPORTED_DATE, key, (10, 1_000, 30, 99_960), "standard", 13, 17) == 1_505_625_000
    assert prices.amount(_SUPPORTED_DATE, key, (10, 1_000, 30, 99_961), "standard", 13, 17) == 7_528_175_000


@pytest.mark.parametrize(("model", "tier", "speed", "short", "long"), [
    ("claude-opus-5.5", "", "standard", 13, 17),
    ("claude-opus-5-5", "batch", "standard", 13, 17),
    ("claude-opus-5-5", "", None, 13, 17),
    ("claude-opus-5-5", "", "standard", 13, None),
    ("claude-opus-5-5", "", "standard", 13, 18),
    ("claude-sonnet-5-5", "", "fast", 13, 17),
])
def test_unknown_rates_and_incomplete_usage_stay_unpriced(prices, model, tier, speed, short, long):
    key = (_SUPPORTED_DATE, model, tier)
    assert prices.amount(_SUPPORTED_DATE, key, (3, 7, 30, 11), speed, short, long) is None


def test_measured_zero_does_not_require_cache_durations(prices):
    key = (_SUPPORTED_DATE, "claude-opus-5-5", "")
    assert prices.amount(_SUPPORTED_DATE, key, (0, 0, 0, 0), "standard", None, None) == 0


def test_first_catalog_identity_is_independent_of_the_price_change():
    assert first_catalog() == {"version": "anthropic-2026-12-16", "in_use_from": "2026-12-16T15:53:44Z"}


def test_offline_entry_prices_requests_without_application_dependencies():
    source = str(Path(aiteam.__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-S", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from aiteam.services.claude_tariff import history
moment = int(sys.argv[2])
print(history().amount(moment, (moment, "claude-opus-5-5", ""), (3, 7, 30, 11), "standard", 13, 17))
for module in ("pydantic", "sqlalchemy", "fastapi", "aiteam.types"):
    assert module not in sys.modules, module
""", source, str(_SUPPORTED_DATE)],
        capture_output=True, check=True, text=True, timeout=15,
    )
    assert proc.stdout.strip() == "355200000"
