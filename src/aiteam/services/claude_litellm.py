"""Build and validate Claude price snapshots from LiteLLM's direct Anthropic entries."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any, Literal, NamedTuple

from pydantic import ValidationError

from aiteam.config.pricing import LITELLM_TABLE_URL
from aiteam.services.pricing_litellm import (
    CatalogRejected,
    overlay_bands,
    rate_move_exceeds_limit,
    read_rate,
    read_table_decimal,
)
from aiteam.types import (
    CatalogSkipReason,
    PricingClaudeCatalog,
    PricingClaudeRateRecord,
    PricingClaudeRates,
)

_RATE_KEYS = {
    "input": "input_cost_per_token",
    "output": "output_cost_per_token",
    "cache_write_5m": "cache_creation_input_token_cost",
    "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
    "cache_read": "cache_read_input_token_cost",
}
_LONG_CONTEXT_THRESHOLD = 100_000
_LONG_CONTEXT_SUFFIX = "_above_100k_tokens"
_VERSION_PREFIX = "litellm-"


class _Band(NamedTuple):
    minimum: int
    maximum: int | None
    suffix: str


def _input_bands(entry: Mapping[str, Any]) -> tuple[_Band, ...] | CatalogSkipReason:
    suffixes = set()
    for key in entry:
        field, separator, band = key.rpartition("_above_")
        if field in _RATE_KEYS.values() and band.endswith("_tokens"):
            suffixes.add(separator + band)
    if suffixes - {_LONG_CONTEXT_SUFFIX}:
        return "other_threshold"

    limit = entry.get("max_input_tokens")
    if suffixes:
        if type(limit) is not int or limit <= _LONG_CONTEXT_THRESHOLD:
            return "contradictory_bands"
        return (
            _Band(0, _LONG_CONTEXT_THRESHOLD, ""),
            _Band(_LONG_CONTEXT_THRESHOLD + 1, limit, _LONG_CONTEXT_SUFFIX),
        )
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise CatalogRejected("structure", "max_input_tokens must be a positive integer")
    return (_Band(0, limit, ""),)


def _fast_multiplier(entry: Mapping[str, Any]) -> Decimal | None:
    options = entry.get("provider_specific_entry")
    if options is None:
        return None
    if not isinstance(options, dict):
        raise CatalogRejected("structure", "provider_specific_entry must be an object")
    factor = read_table_decimal(options, "fast")
    if factor == 0:
        raise CatalogRejected("structure", "fast multiplier must be positive")
    return factor


def _scale_rate(rate: Decimal | None, factor: Decimal) -> Decimal | None:
    if rate is None or factor == 1:
        return rate
    with localcontext() as context:
        # A product needs at most the sum of both coefficients' digits.
        context.prec = len(rate.as_tuple().digits) + len(factor.as_tuple().digits)
        return rate * factor


def _current_starts(records: list[PricingClaudeRateRecord]) -> dict[tuple[str, str], datetime]:
    starts: dict[tuple[str, str], datetime] = {}
    for record in records:
        key = record.model, record.speed
        previous = starts.get(key)
        if record.effective_from is not None and (previous is None or previous < record.effective_from):
            starts[key] = record.effective_from
    return starts


def _map_model(
    model: str, entry: Mapping[str, Any], bands: tuple[_Band, ...],
    starts: Mapping[tuple[str, str], datetime], fetched_at: datetime,
) -> list[PricingClaudeRateRecord]:
    multipliers: dict[Literal["standard", "fast"], Decimal] = {"standard": Decimal(1)}
    fast = _fast_multiplier(entry)
    if fast is not None:
        multipliers["fast"] = fast
    rows = []
    for band in bands:
        amounts = {name: read_rate(entry, key + band.suffix) for name, key in _RATE_KEYS.items()}
        for speed, factor in multipliers.items():
            rates = PricingClaudeRates.model_validate({
                name: _scale_rate(amount, factor) for name, amount in amounts.items()
            })
            rows.append(PricingClaudeRateRecord(
                model=model, speed=speed, min_input_tokens=band.minimum, max_input_tokens=band.maximum,
                rates=rates, source_url=LITELLM_TABLE_URL, verified_at=fetched_at,
                effective_from=starts.get((model, speed)),
            ))
    return rows


def _map_entries(
    table: Mapping[str, Any], base: PricingClaudeCatalog, fetched_at: datetime,
) -> tuple[list[PricingClaudeRateRecord], dict[str, CatalogSkipReason]]:
    starts = _current_starts(base.records)
    mapped = []
    skipped: dict[str, CatalogSkipReason] = {}
    for model, entry in table.items():
        if (not isinstance(entry, dict) or entry.get("litellm_provider") != "anthropic"
                or "/" in model or entry.get("mode") != "chat"):
            continue
        try:
            bands = _input_bands(entry)
            if isinstance(bands, str):
                skipped[model] = bands
                continue
            mapped.extend(_map_model(model, entry, bands, starts, fetched_at))
        except CatalogRejected as exc:
            raise CatalogRejected(
                exc.code, f"{model}: {exc.detail}", model=model, skipped_models=skipped,
            ) from exc
        except ValidationError as exc:
            raise CatalogRejected(
                "structure", f"{model}: {exc.error_count()} record validation errors",
                model=model, skipped_models=skipped,
            ) from exc
    return mapped, skipped


def _adopt(kept: PricingClaudeRateRecord, fetched: PricingClaudeRateRecord) -> PricingClaudeRateRecord:
    """One band in the catalog and the table alike: the table owns its rates and when they were checked.

    A band the table wrote whole (sourced to the table) is the table's again. On a band a person
    wrote, the input limits and source stay as written, however often its rates have changed: rates
    the table confirms keep the band as it is, checked now; rates that differ are the table's. A
    Claude rate records no notes, and whether its prices were fetched is told per catalog
    (claude_pricing.catalog_in_use), so the source keeps saying who wrote the band.
    """
    if kept.source_url == LITELLM_TABLE_URL:
        return fetched
    if kept.rates.model_dump() == fetched.rates.model_dump():  # compared as numbers: 12.50 is 12.5
        return kept.model_copy(update={"verified_at": fetched.verified_at})
    return kept.model_copy(update={"rates": fetched.rates, "verified_at": fetched.verified_at})


def _merge(
    base: PricingClaudeCatalog, mapped: list[PricingClaudeRateRecord], fetched_at: datetime,
) -> PricingClaudeCatalog:
    """``base`` with the mapped rates laid over its current periods band by band (``overlay_bands``).

    Older periods of a speed are a group of their own, which the table never lists, so they stay.
    """
    if not mapped:
        raise CatalogRejected("structure", "the table lists no priced Anthropic chat model")
    priced = {row.model for row in mapped}
    records = overlay_bands(base.records, mapped, group=lambda row: (row.model, row.speed, row.effective_from),
                            adopt=_adopt)
    try:
        return PricingClaudeCatalog(
            schema_version=base.schema_version, version=_VERSION_PREFIX, currency=base.currency,
            records=records,
            unpriced_models=[entry for entry in base.unpriced_models if entry.model not in priced],
            in_use_from=fetched_at,
        )
    except ValidationError as exc:
        raise CatalogRejected("structure", f"{exc.error_count()} catalog validation errors") from exc


def _current_bands(catalog: PricingClaudeCatalog) -> dict[tuple[str, str], list[PricingClaudeRateRecord]]:
    starts = _current_starts(catalog.records)
    bands: dict[tuple[str, str], list[PricingClaudeRateRecord]] = {}
    for row in catalog.records:
        key = (row.model, row.speed)
        if row.effective_from == starts.get(key):
            bands.setdefault(key, []).append(row)
    return bands


def _check_overlap(old: PricingClaudeRateRecord, new: PricingClaudeRateRecord) -> None:
    # A band may be split or merged. Compare the two prices of the same prompt length.
    minimum = max(old.min_input_tokens, new.min_input_tokens)
    if any(limit is not None and limit < minimum for limit in (old.max_input_tokens, new.max_input_tokens)):
        return
    for name in _RATE_KEYS:
        was, now = getattr(old.rates, name), getattr(new.rates, name)
        if rate_move_exceeds_limit(was, now):
            raise CatalogRejected(
                "rate_jump", f"{new.model} {new.speed} from {minimum} {name} {was} -> {now}", model=new.model,
            )


def _check_rate_moves(candidate: PricingClaudeCatalog, current: PricingClaudeCatalog) -> None:
    before = _current_bands(current)
    for key, bands in _current_bands(candidate).items():
        for new in bands:
            for old in before.get(key, ()):
                _check_overlap(old, new)


def _check_rate_order(catalog: PricingClaudeCatalog) -> None:
    for row in catalog.records:
        rates = row.rates
        if rates.output < rates.input or (rates.cache_read is not None and rates.cache_read > rates.input):
            raise CatalogRejected("rate_order", f"{row.model} {row.speed} from {row.min_input_tokens}",
                                  model=row.model)


def _record_content(
    row: PricingClaudeRateRecord,
) -> tuple[str, str, str, int, int | None, tuple[tuple[int, int] | None, ...]]:
    start = row.effective_from.astimezone(UTC).isoformat() if row.effective_from is not None else ""
    rates = tuple(rate.as_integer_ratio() if rate is not None else None for rate in row.rates.model_dump().values())
    return row.model, row.speed, start, row.min_input_tokens, row.max_input_tokens, rates


def content_key(catalog: PricingClaudeCatalog) -> str:
    """Hash prices and coverage independently of provenance, fetch times and decimal formatting."""
    data = (
        catalog.schema_version,
        catalog.currency,
        sorted(_record_content(row) for row in catalog.records),
        sorted((row.model, row.reason) for row in catalog.unpriced_models),
    )
    serialized = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def publication(
    built: PricingClaudeCatalog, current: PricingClaudeCatalog,
) -> tuple[PricingClaudeCatalog | None, bool]:
    """What a check that built ``built`` while ``current`` is in use publishes, and whether the prices changed.

    The same prices publish nothing: a Claude catalog holds no check date of its own (the check's
    state keeps it, claude_pricing.last_checked), and its start of use moves only with its prices.
    The automatic check and the bundled table's refresh both follow this.
    """
    if content_key(built) == content_key(current):
        return None, False
    return built, True


def build_catalog(
    table: Mapping[str, Any], *, base: PricingClaudeCatalog, current: PricingClaudeCatalog, fetched_at: datetime,
) -> tuple[PricingClaudeCatalog, dict[str, CatalogSkipReason]]:
    """Overlay the bundled Claude catalog band by band, keeping its older effective periods.

    The structure, tenfold rate bound and price order must pass before use.
    """
    mapped, skipped = _map_entries(table, base, fetched_at)
    try:
        candidate = _merge(base, mapped, fetched_at)
        _check_rate_moves(candidate, current)
        _check_rate_order(candidate)
    except CatalogRejected as exc:
        raise CatalogRejected(exc.code, exc.detail, model=exc.model, skipped_models=skipped) from exc
    day = fetched_at.astimezone(UTC).date().isoformat()
    version = f"{_VERSION_PREFIX}{day}-{content_key(candidate)[:8]}"
    return candidate.model_copy(update={"version": version}), skipped
