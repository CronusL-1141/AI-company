"""Offline, per-request Claude API equivalents in integer picodollars."""

from __future__ import annotations

import json
import logging
from bisect import bisect_left, bisect_right
from decimal import Decimal, InvalidOperation
from functools import cache, cached_property, lru_cache
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import NamedTuple

from aiteam.clock import parse_utc
from aiteam.config.pricing import pricing_directory
from aiteam.database_path import default_db_path
from aiteam.file_lock import wait_for_release
from aiteam.usage_tally import BucketKey, Layers

logger = logging.getLogger(__name__)
PUBLICATION_LOCK = "publish.lock"


class Charge(NamedTuple):
    amount_pico_usd: int
    record_index: int


class _Rates(NamedTuple):
    input: int
    output: int
    cache_write_5m: int | None
    cache_write_1h: int | None
    cache_read: int | None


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
            rates = _Rates(**{
                name: _picos_per_token(value) if value is not None else None
                for name, value in row["rates"].items()
            })
            interval = _Interval(row["min_input_tokens"], row["max_input_tokens"], rates, index)
            groups.setdefault(row["model"], {}).setdefault(row["speed"], {}).setdefault(epoch, []).append(interval)
        self._models = {
            model: {speed: sorted(periods.items(), reverse=True) for speed, periods in speeds.items()}
            for model, speeds in groups.items()
        }

    @cached_property
    def coverage(self) -> dict[str, frozenset[tuple]]:
        """What can be quoted per model: each speed, start and input interval, and which rates it states."""
        return {
            model: frozenset(
                (speed, start, row.minimum, row.maximum, *(rate is not None for rate in row.rates))
                for speed, periods in speeds.items() for start, rows in periods for row in rows
            )
            for model, speeds in self._models.items()
        }

    def quote(
        self, moment: float | None, model: str | None, service_tier: str | None,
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
        if moment is not None:
            intervals = next(
                (rows for start, rows in periods if start <= moment),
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
        amount = inputs * rates.input + outputs * rates.output
        for tokens, price in ((reads, rates.cache_read), (short, rates.cache_write_5m), (long, rates.cache_write_1h)):
            if tokens and price is None:
                return "cache_rate_missing"
            if price is not None:
                amount += tokens * price
        return Charge(amount, interval.record_index)


def bundled_catalog_bytes() -> bytes:
    return files("aiteam").joinpath("data", "claude_pricing.json").read_bytes()


@cache
def _bundled_data() -> dict:
    return json.loads(bundled_catalog_bytes())


def first_catalog() -> dict:
    """The identity and UTC start of the first bundled price catalog."""
    data = _bundled_data()
    return {"version": data["version"], "in_use_from": data["in_use_from"]}


def catalog_directory(database: Path | None = None) -> Path:
    """Use the ledger directory even when the desktop data directory is elsewhere."""
    return pricing_directory((database or default_db_path()).resolve().parent) / "claude"


class _PricePeriod(NamedTuple):
    start: float
    catalog: dict | None
    tariff: Tariff | None  # An unreadable period is a gap, never an extension of the previous prices.


@cache
def _first_period() -> _PricePeriod:
    return _PricePeriod(float("-inf"), _bundled_data(), Tariff(_bundled_data()))


def _include_upgrade(periods: list[_PricePeriod]) -> _PricePeriod | None:
    """Reapply the bundle at midnight UTC, ahead of any download at the exact same time."""
    bundle = _bundled_data()
    latest = max(parse_utc(row["verified_at"]) for row in bundle["records"] + bundle["unpriced_models"])
    start = latest.replace(hour=0, minute=0, second=0, microsecond=0)
    index = bisect_left(periods, start.timestamp(), key=lambda period: period.start)
    previous = periods[index - 1].catalog
    if index == 1 or previous is None:
        return None  # Already on the bundle, or missing the preceding download.
    known = {row["model"] for row in bundle["records"]}
    extra = [row for row in previous["records"] if row["model"] not in known]
    retained = {row["model"] for row in extra}
    catalog = {
        **bundle, "in_use_from": start.isoformat(), "records": bundle["records"] + extra,
        "unpriced_models": [row for row in bundle["unpriced_models"] if row["model"] not in retained],
    }
    upgrade = _PricePeriod(start.timestamp(), catalog, Tariff(catalog))
    periods.insert(index, upgrade)
    return upgrade


class TariffHistory:
    """One immutable view for an entire parse, including the original bundled rates."""

    def __init__(self, downloads: list[_PricePeriod], *, pending: bool = False) -> None:
        periods = [_first_period(), *sorted(downloads, key=lambda period: period.start)]
        upgrade = _include_upgrade(periods) if downloads else None
        current = next(period for period in reversed(periods) if period.catalog is not None)
        self.latest = current.catalog
        self.downloaded = current is not periods[0] and current is not upgrade
        self.pending = pending
        self.invalid = pending or current is not periods[-1]
        self.revision = tuple((period.start, period.tariff is not None) for period in periods)
        self._starts = tuple(period.start for period in periods[1:])
        self._periods = tuple(periods)

    def _index_at(self, moment: float) -> int:
        return bisect_right(self._starts, moment)

    def catalog_at(self, moment: float) -> dict:
        """Last readable catalog at the same boundary that prices the request."""
        active = self._periods[:self._index_at(moment) + 1]
        return next(period.catalog for period in reversed(active) if period.catalog is not None)

    def covered_since(self) -> dict[str, float]:
        """Per model, the start of the last price period that can quote more than the one before it.

        Only such a period can give an amount to a request left without one: where a period merely
        changes a rate, an earlier period already quoted the request (see ``amount``).
        """
        since: dict[str, float] = {}
        before: dict[str, frozenset[tuple]] = {}
        for period in self._periods:
            if period.tariff is None:
                continue
            for model, covered in period.tariff.coverage.items():
                if covered - before.get(model, frozenset()):
                    since[model] = period.start
            before = period.tariff.coverage
        return since

    def amount(
        self, moment: float, key: BucketKey, layers: Layers,
        speed: str | None, short: int | None, long: int | None,
    ) -> int | None:
        """Return the first established price. Never guess across a broken local snapshot."""
        if self.pending:
            raise PriceHistoryGap
        _, model, tier = key
        # Only a missing quote can consult later snapshots. The first successful price wins.
        for index in range(self._index_at(moment), len(self._periods)):
            tariff = self._periods[index].tariff
            if tariff is None:
                raise PriceHistoryGap
            result = tariff.quote(moment, model, tier, layers, speed, short, long)
            if isinstance(result, Charge):
                return result.amount_pico_usd
        return None


class PriceHistoryGap(Exception):  # noqa: N818 - names a missing historical period
    """No new amount can safely replace this quarter's previously settled subtotal."""


class _SnapshotFile(NamedTuple):
    path: Path
    mtime: int
    size: int
    inode: int


@lru_cache(maxsize=512)
def _read_period(file: _SnapshotFile) -> _PricePeriod:
    """Cache only successful loads. A restored file can be read again without a restart."""
    payload = file.path.read_bytes()
    if sha256(payload).hexdigest() != file.path.stem.partition("_")[2]:
        raise ValueError("Claude price file does not match its content digest")
    catalog = json.loads(payload)
    start = parse_utc(catalog["in_use_from"])
    if start is None or start != parse_utc(file.path.stem.partition("_")[0]) or not catalog["version"]:
        raise ValueError("missing Claude catalog start or identity")
    return _PricePeriod(start.timestamp(), catalog, Tariff(catalog))


@lru_cache(maxsize=512)
def _warn_unreadable(file: _SnapshotFile) -> None:
    """Log a broken period once per state of its file (cached): the reaper reads the history every cycle."""
    logger.warning("Unreadable Claude price period from %s", file.path.stem.partition("_")[0])


def history(directory: Path | None = None, *, measuring: bool = False) -> TariffHistory:
    """Notice new prices once per transcript. An overview read never waits for publication."""
    try:
        folder = directory or catalog_directory()
    except FileNotFoundError:
        return TariffHistory([])
    if measuring:
        # Lines already present at this point predate a later publisher. Let a
        # publisher that has already stamped its start finish the atomic rename.
        try:
            wait_for_release(folder / PUBLICATION_LOCK, patience=2.0)
        except OSError as exc:
            logger.warning("Claude prices not ready, deferring amounts: %s", type(exc).__name__)
            return TariffHistory([], pending=True)

    periods = []
    for path in folder.glob("*.json"):
        # The activation time survives even a truncated payload. Keep a boundary
        # there so a later measurement cannot reprice old usage at an older rate.
        start = parse_utc(path.stem.partition("_")[0])
        if start is None:
            continue
        file = _SnapshotFile(path, 0, 0, 0)
        try:
            stat = path.stat()
            file = _SnapshotFile(path, stat.st_mtime_ns, stat.st_size, stat.st_ino)
            periods.append(_read_period(file))
        except (OSError, ValueError, KeyError, AttributeError, TypeError, InvalidOperation):
            periods.append(_PricePeriod(start.timestamp(), None, None))
            _warn_unreadable(file)
    return TariffHistory(periods)
