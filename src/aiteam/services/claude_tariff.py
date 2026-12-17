"""Offline, per-request Claude API equivalents in integer picodollars."""

from __future__ import annotations

import json
from decimal import Decimal
from functools import cache
from importlib.resources import files
from typing import NamedTuple

from aiteam.clock import parse_utc
from aiteam.usage_tally import BucketKey, Layers


class Charge(NamedTuple):
    amount_pico_usd: int
    record_index: int


class _Rates(NamedTuple):
    input: int
    output: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int


class _Interval(NamedTuple):
    minimum: int
    maximum: int | None
    rates: _Rates
    record_index: int

    def covers(self, prompt: int) -> bool:
        return self.minimum <= prompt and (self.maximum is None or prompt <= self.maximum)


def _picos_per_token(rate: str) -> int:
    # A dollar per million tokens equals one million picodollars per token.
    numerator, denominator = Decimal(rate).as_integer_ratio()
    amount, fractional = divmod(numerator * 1_000_000, denominator)
    if fractional:
        raise ValueError("a per-million rate must yield whole picodollars per token")
    return amount


class Tariff:
    """Index a catalog by model, speed, effective time, then prompt interval."""

    def __init__(self, catalog: dict) -> None:
        self._unpriced: dict[str, str] = {row["model"]: row["reason"] for row in catalog["unpriced_models"]}
        groups: dict[str, dict[str, dict[float, list[_Interval]]]] = {}
        for index, row in enumerate(catalog["records"]):
            raw_start = row.get("effective_from")
            start = parse_utc(raw_start)
            if raw_start is not None and start is None:
                raise ValueError("invalid Claude rate effective_from")
            epoch = start.timestamp() if start is not None else float("-inf")
            rates = _Rates(**{name: _picos_per_token(value) for name, value in row["rates"].items()})
            interval = _Interval(row["min_input_tokens"], row["max_input_tokens"], rates, index)
            groups.setdefault(row["model"], {}).setdefault(row["speed"], {}).setdefault(epoch, []).append(interval)
        self._models = {
            model: {speed: sorted(periods.items(), reverse=True) for speed, periods in speeds.items()}
            for model, speeds in groups.items()
        }

    def quote(
        self, bucket_epoch: int | None, model: str | None, service_tier: str | None,
        layers: Layers, speed: str | None, short: int | None, long: int | None,
    ) -> Charge | str:
        """Return the amount and catalog row index, or a reason for missing coverage."""
        speeds = self._models.get(model or "")
        if speeds is None:
            return self._unpriced.get(model or "", "model_not_in_catalog")
        if service_tier not in (None, "", "standard"):
            return "service_tier_not_in_catalog"
        if not speed:
            return "speed_missing"
        if speed not in speeds:
            return "speed_not_in_catalog"

        periods = speeds[speed]
        intervals = periods[0][1]
        if bucket_epoch is not None:
            intervals = next(
                (rows for start, rows in periods if start <= bucket_epoch),
                periods[-1][1],
            )
        inputs, outputs, writes, reads = layers
        prompt = inputs + writes + reads
        interval = next((row for row in intervals if row.covers(prompt)), None)
        if interval is None:
            return "input_interval_not_in_catalog"
        if writes and (short is None or long is None):
            return "cache_duration_missing"
        short, long = short or 0, long or 0
        if short + long != writes:
            return "cache_creation_mismatch"

        rates = interval.rates
        amount = (
            inputs * rates.input + outputs * rates.output + reads * rates.cache_read
            + short * rates.cache_write_5m + long * rates.cache_write_1h
        )
        return Charge(amount, interval.record_index)


def bundled_catalog_bytes() -> bytes:
    return files("aiteam").joinpath("data", "claude_pricing.json").read_bytes()


@cache
def _bundled_data() -> dict:
    return json.loads(bundled_catalog_bytes())


@cache
def _bundled_tariff() -> Tariff:
    return Tariff(_bundled_data())


def first_catalog() -> dict:
    """The identity and UTC start of the first bundled price catalog."""
    data = _bundled_data()
    return {"version": data["version"], "in_use_from": data["in_use_from"]}


def amount_pico_usd(
    key: BucketKey, layers: Layers, speed: str | None, short: int | None, long: int | None,
) -> int | None:
    """Quote one snapshot using the bucket, model and tier fixed by its first timed row."""
    epoch, model, tier = key
    result = _bundled_tariff().quote(epoch, model, tier, layers, speed, short, long)
    return result.amount_pico_usd if isinstance(result, Charge) else None
