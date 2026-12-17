"""LiteLLM's public price table onto the OS price catalog, checked before use (task 79ba5f70).

Pure: no file, network or clock access. ``build_catalog`` maps the table's
unprefixed OpenAI chat entries, lays them over the bundled catalog (LiteLLM wins
per model) and runs the three checks; ``CatalogRejected`` says why a result must
be discarded. The table is read strictly: a repeated key rejects it, every rate
keeps its published digits, and a model whose input bands cannot be taken as
listed is left out and named. Rates are compared exactly, whatever their digits.
Design: docs/pricing-auto-maintenance-design.md.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple, get_args

from pydantic import ValidationError

from aiteam.services.pricing import FETCHED_RATE_MARK, decode_pricing_json
from aiteam.types import CatalogSkipReason, PricingCatalog, PricingRateRecord, PricingRates

VERSION_PREFIX = "litellm-"
# Rates the table lists without an official OpenAI page of their own point here.
OFFICIAL_PRICING_URL = "https://developers.openai.com/api/docs/pricing"
# Key suffix -> catalog tier. LiteLLM spells Fast "priority" and Batch "batches".
TIER_SUFFIXES = {"": "standard", "_priority": "fast", "_ultrafast": "ultrafast", "_batches": "batch", "_flex": "flex"}
# Requests above this many input tokens use the "_above_272k_tokens" rates, whole.
LONG_CONTEXT_THRESHOLD = 272_000
_LONG_BAND = "_above_272k_tokens"
_ANY_TOKEN_BAND = re.compile(r"_above_(\d+k?)_tokens")
_TOKEN_MODES = frozenset({"chat", "responses"})
# A rate may move at most tenfold (10 ** 1) either way against the catalog in use.
MAX_RATE_MOVE_POWER = 1
# What a fetched rate's notes say for people, after the mark that tells it fetched.
_NOTE_FETCHED = "费率取自 LiteLLM 公共价格表（BerriAI/litellm 的 model_prices_and_context_window.json），未经人工核对。"
_NOTE_LONG = f"输入超过 {LONG_CONTEXT_THRESHOLD} tokens 时整次请求使用长上下文费率，不作累进分段计价。"
_NOTE_WRITE = "LiteLLM 未列缓存写入价；按 LiteLLM 的计价规则，缓存写入按普通输入价计。"
SKIP_REASONS = frozenset(get_args(CatalogSkipReason))


class CatalogRejected(ValueError):  # noqa: N818 - a verdict on the data, raised as a ValueError
    """A fetched table that must not replace the catalog in use; ``code`` says which check.

    ``detail`` is for the message only and may quote the table: what is reported
    of a rejection is its code, the ``model`` a check named, and the models left out
    (``skipped_models``, with why).
    """

    def __init__(self, code: str, detail: str = "", *, model: str | None = None,
                 skipped_models: Mapping[str, CatalogSkipReason] | None = None) -> None:
        self.code = code
        self.detail = detail
        self.model = model
        self.skipped_models: dict[str, CatalogSkipReason] = dict(skipped_models or {})
        super().__init__(f"{code}: {detail}" if detail else code)


def decode_table(raw: bytes | str) -> Mapping[str, Any]:
    """The table's JSON, every rate kept as an exact decimal; a key repeated anywhere rejects it."""
    try:
        table = decode_pricing_json(raw, parse_float=Decimal)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CatalogRejected("structure", "the table is not JSON") from exc
    except ValueError as exc:  # the parser would keep the last of the values silently
        raise CatalogRejected("structure", "the table repeats a key") from exc
    if not isinstance(table, dict):
        raise CatalogRejected("structure", "the table is not a JSON object")
    return table


def _shifted(value: Decimal, places: int) -> Decimal:
    """``value`` times 10 ** ``places``, exactly: only the exponent moves, so no arithmetic
    context rounds a number with more than 28 significant digits."""
    sign, digits, exponent = value.as_tuple()
    return Decimal((sign, digits, exponent + places))


def _per_million(per_token: Decimal) -> Decimal:
    """A finite non-negative rate per token as the rate per million tokens, exactly.

    Trailing zeros are dropped and the result is plain.
    """
    if not per_token:
        return Decimal(0)
    sign, digits, exponent = _shifted(per_token, 6).as_tuple()
    while digits[-1] == 0 and exponent < 0:
        digits, exponent = digits[:-1], exponent + 1
    if exponent > 0:
        digits, exponent = digits + (0,) * exponent, 0
    return Decimal((sign, digits, exponent))


def read_table_decimal(entry: Mapping[str, Any], key: str) -> Decimal | None:
    """Read an optional, finite, non-negative number from a decoded LiteLLM entry."""
    value = entry.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise CatalogRejected("structure", f"{key} is not a number")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise CatalogRejected("structure", f"{key} is not a number") from exc
    if not number.is_finite() or number < 0:
        raise CatalogRejected("structure", f"{key} is not a finite non-negative number")
    return number


def read_rate(entry: Mapping[str, Any], key: str) -> Decimal | None:
    """Read a LiteLLM per-token rate as USD per million tokens, exactly."""
    per_token = read_table_decimal(entry, key)
    return _per_million(per_token) if per_token is not None else None


def _source_url(entry: Mapping[str, Any]) -> str:
    source = entry.get("source")
    if isinstance(source, str):
        try:
            return PricingRateRecord.validate_source_url(source)
        except ValueError:
            pass
    return OFFICIAL_PRICING_URL


def _band_record(
    model: str, entry: Mapping[str, Any], suffix: str, band: str, interval: tuple[int, int | None],
    fetched_at: datetime,
) -> PricingRateRecord | None:
    """One tier and input band of ``entry``, when its input and output rates are both listed."""
    input_rate = read_rate(entry, f"input_cost_per_token{band}{suffix}")
    output_rate = read_rate(entry, f"output_cost_per_token{band}{suffix}")
    if input_rate is None or output_rate is None:
        return None
    write_rate = read_rate(entry, f"cache_creation_input_token_cost{band}{suffix}")
    notes = [FETCHED_RATE_MARK, _NOTE_FETCHED]  # the mark first (services.pricing.rate_verification)
    if band:
        notes.append(_NOTE_LONG)
    if write_rate is None:
        # LiteLLM bills an unlisted cache write at the request's own input rate.
        write_rate = input_rate
        notes.append(_NOTE_WRITE)
    return PricingRateRecord(
        model=model, tier=TIER_SUFFIXES[suffix], min_input_tokens=interval[0], max_input_tokens=interval[1],
        rates=PricingRates(
            input=input_rate, cached_input=read_rate(entry, f"cache_read_input_token_cost{band}{suffix}"),
            cache_write=write_rate, output=output_rate,
        ),
        source_url=_source_url(entry), verified_at=fetched_at, effective_from=None, effective_until=None,
        notes=" ".join(notes),
    )


def _input_limit(entry: Mapping[str, Any]) -> int | None:
    limit = entry.get("max_input_tokens")
    return limit if type(limit) is int and limit > 0 else None


def _unrepresentable(entry: Mapping[str, Any]) -> CatalogSkipReason | None:
    """Why the catalog cannot take the entry's input bands as listed, or None."""
    thresholds = {match.group(1) for key in entry for match in _ANY_TOKEN_BAND.finditer(key)}
    if thresholds - {"272k"}:
        return "other_threshold"
    if thresholds and (_input_limit(entry) or 0) <= LONG_CONTEXT_THRESHOLD:
        return "contradictory_bands"
    return None


def _model_records(model: str, entry: Mapping[str, Any], fetched_at: datetime) -> list[PricingRateRecord]:
    limit = _input_limit(entry)
    long_context = any(_LONG_BAND in key for key in entry)  # then limit > the threshold (_unrepresentable)
    short = (0, LONG_CONTEXT_THRESHOLD if long_context else limit)
    long = (LONG_CONTEXT_THRESHOLD + 1, limit)
    records = []
    for suffix in TIER_SUFFIXES:
        for band, interval in (("", short), (_LONG_BAND, long)):
            record = _band_record(model, entry, suffix, band, interval, fetched_at)
            if record is not None:
                records.append(record)
    return records


class MappedTable(NamedTuple):
    """The table's OpenAI chat entries as catalog records by model, and the models left out with why."""

    records: dict[str, list[PricingRateRecord]]
    skipped_models: dict[str, CatalogSkipReason]


def map_openai_entries(table: Mapping[str, Any], *, fetched_at: datetime) -> MappedTable:
    """The table's unprefixed OpenAI chat and responses entries as catalog records, by model.

    Other modes (embeddings, images, audio, realtime) are not token-priced chat and
    are left out, as is an entry that lists no tier with both an input and an
    output rate. A chat entry whose input bands the catalog cannot take as listed
    is left out and named in ``skipped_models`` (its bundled records stay). A malformed
    rate raises CatalogRejected, naming its model and the models left out so far.
    """
    records: dict[str, list[PricingRateRecord]] = {}
    skipped_models: dict[str, CatalogSkipReason] = {}
    for model, entry in table.items():
        if (not isinstance(entry, dict) or entry.get("litellm_provider") != "openai" or "/" in model
                or entry.get("mode") not in _TOKEN_MODES):
            continue
        reason = _unrepresentable(entry)
        if reason is not None:
            skipped_models[model] = reason
            continue
        try:
            found = _model_records(model, entry, fetched_at)
        except CatalogRejected as exc:
            raise CatalogRejected(exc.code, f"{model}: {exc.detail}", model=model,
                                  skipped_models=skipped_models) from exc
        except ValidationError as exc:
            raise CatalogRejected("structure", f"{model}: {exc.error_count()} record validation errors",
                                  model=model, skipped_models=skipped_models) from exc
        if found:
            records[model] = found
    return MappedTable(records, skipped_models)


def content_key(catalog: PricingCatalog) -> str:
    """What a catalog prices, without its version and verification times: equal keys price alike."""
    data = catalog.model_dump(mode="json", exclude={"version", "verified_at"})
    for record in data["records"]:
        record.pop("verified_at")
    for mode in data["speed_modes"]:
        mode.pop("verified_at")
    serialized = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def merge_catalog(
    base: PricingCatalog, mapped: Mapping[str, list[PricingRateRecord]], *, fetched_at: datetime,
) -> PricingCatalog:
    """``base`` with each mapped model's records replaced by LiteLLM's (raises CatalogRejected).

    Aliases, explicitly unpriced models and speed modes stay the base's; a model
    the table now prices leaves the unpriced list, and a table entry named like a
    base alias is not a model of its own (the alias keeps routing to its target).
    """
    overlay = {model: records for model, records in mapped.items() if model not in base.aliases}
    if not overlay:
        raise CatalogRejected("structure", "the table lists no priced OpenAI chat model")
    records = [record for record in base.records if record.model not in overlay]
    records += [record for model in sorted(overlay) for record in overlay[model]]
    try:
        merged = PricingCatalog(
            schema_version=1, version=VERSION_PREFIX, currency="USD", verified_at=fetched_at, records=records,
            aliases=dict(base.aliases),
            unpriced_models=[entry for entry in base.unpriced_models if entry.model not in overlay],
            speed_modes=list(base.speed_modes),
        )
    except ValidationError as exc:
        raise CatalogRejected("structure", f"{exc.error_count()} catalog validation errors") from exc
    version = f"{VERSION_PREFIX}{fetched_at.date().isoformat()}-{content_key(merged)[:8]}"
    return merged.model_copy(update={"version": version})


def _interval_key(record: PricingRateRecord) -> tuple[str, str, int]:
    return record.model, record.tier, record.min_input_tokens


def check_rate_order(catalog: PricingCatalog) -> None:
    """Every record prices output >= input >= cached input (raises CatalogRejected)."""
    for record in catalog.records:
        rates = record.rates
        cached = rates.cached_input if rates.cached_input is not None else rates.input
        if not rates.output >= rates.input >= cached:
            raise CatalogRejected("rate_order", f"{record.model} {record.tier} from {record.min_input_tokens}",
                                  model=record.model)


def rate_move_exceeds_limit(was: Decimal | None, now: Decimal | None) -> bool:
    """Whether two listed rates differ by more than the allowed factor, exactly."""
    if was is None or now is None or was == now:
        return False
    return not was or not now or max(was, now) > _shifted(min(was, now), MAX_RATE_MOVE_POWER)


def check_rate_moves(candidate: PricingCatalog, current: PricingCatalog) -> None:
    """No rate moves more than tenfold either way against ``current`` (raises CatalogRejected).

    Records are matched by model, tier and the start of their input band; a rate
    one side does not list is not compared. Zero to non-zero (or back) is a move
    beyond any factor. Exactly tenfold passes, whatever the digits.
    """
    before = {_interval_key(record): record.rates for record in current.records}
    for record in candidate.records:
        old = before.get(_interval_key(record))
        if old is None:
            continue
        for name in ("input", "cached_input", "cache_write", "output"):
            was, now = getattr(old, name), getattr(record.rates, name)
            if rate_move_exceeds_limit(was, now):
                raise CatalogRejected(
                    "rate_jump", f"{record.model} {record.tier} from {record.min_input_tokens} {name} {was} -> {now}",
                    model=record.model,
                )


def build_catalog(
    table: Mapping[str, Any], *, base: PricingCatalog, current: PricingCatalog, fetched_at: datetime,
) -> tuple[PricingCatalog, dict[str, CatalogSkipReason]]:
    """The catalog the table makes of ``base``, after all three checks, and the models left out.

    Raises CatalogRejected, which names the models left out too: a table whose every
    model was left out still says why.
    """
    mapped = map_openai_entries(table, fetched_at=fetched_at)
    try:
        merged = merge_catalog(base, mapped.records, fetched_at=fetched_at)
        check_rate_moves(merged, current)
        check_rate_order(merged)
    except CatalogRejected as exc:
        raise CatalogRejected(exc.code, exc.detail, model=exc.model, skipped_models=mapped.skipped_models) from exc
    return merged, mapped.skipped_models
