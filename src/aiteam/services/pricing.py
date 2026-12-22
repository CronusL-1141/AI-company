"""Versioned API-equivalent pricing without account or storage access.

Quoting is pure. ``choose_catalog`` decides which catalog file prices: an explicit
path, ``AITEAM_PRICING_CATALOG``, the automatic refresh's local file
(services/pricing_refresh.py) or the bundled one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from importlib.resources import files
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import BaseModel

from aiteam.config.pricing import pricing_directory
from aiteam.types import (
    PricingCatalog,
    PricingCatalogChoice,
    PricingCatalogInUse,
    PricingQuoteItem,
    PricingQuoteRequest,
    PricingQuoteResponse,
    PricingRateRecord,
    PricingRequestLine,
    PricingVerificationSignal,
    RateVerification,
)

logger = logging.getLogger(__name__)

PRICE_VERIFICATION_MAX_AGE = timedelta(days=30)
# The notes of every rate the automatic refresh writes open with a mark; what they say
# for people follows it and may be reworded freely. A stored rate is told fetched by the
# mark: rate records carry no field of their own for it, as stored catalogs are read by
# older versions that reject a key they do not know. The mark is a stored format: after
# its fixed opening it names the source and its own version, and any mark with that
# opening reads as fetched, so a later version may write another without an older one
# taking its rates for verified by a person.
_FETCHED_MARK_OPENING = "[aiteam:fetched:"
# A band the table wrote whole: no person wrote its limits, dates, source or notes.
FETCHED_RATE_MARK = f"{_FETCHED_MARK_OPENING}litellm:v1]"
# A band a person wrote, whose rates the table changed: the notes the person wrote follow
# the mark unchanged, and every other field stays theirs on later checks.
REPRICED_MARK = f"{_FETCHED_MARK_OPENING}litellm:v1:rates]"
# What the refresh's notes opened with before the mark (task 79ba5f70, never released);
# still read as fetched.
_FETCHED_RATE_SENTENCE = (
    "费率取自 LiteLLM 公共价格表（BerriAI/litellm 的 model_prices_and_context_window.json），未经人工核对。"
)


def rate_verification(record: PricingRateRecord) -> RateVerification:
    """Whether a rate was fetched from LiteLLM's table, unreviewed, or verified by a person."""
    return "fetched" if record.notes.startswith((_FETCHED_MARK_OPENING, _FETCHED_RATE_SENTENCE)) else "manual"


def written_by_table(record: PricingRateRecord) -> bool:
    """Whether the table wrote the whole band. A mark this version does not know counts as a band a
    person wrote: a later check then keeps its fields rather than drop what a person may have written."""
    return record.notes.startswith((FETCHED_RATE_MARK, _FETCHED_RATE_SENTENCE))


class AppliedRate(NamedTuple):
    """The rate a request was priced with: when and how it was verified. Both None: it had none."""

    model: str | None
    canonical_model: str | None
    verified_at: datetime | None = None
    verification: RateVerification | None = None


def price_verification_signals(rates: Iterable[AppliedRate], *, now: datetime) -> list[PricingVerificationSignal]:
    """Describe the rates requests were priced with, by model, without changing their amounts.

    The oldest applied rate wins for a model; unrelated tiers, models and the
    catalog's top-level timestamp cannot refresh it. Missing prices remain a
    separate signal. A future date never implies freshness.
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    groups: dict[str, list[AppliedRate]] = {}
    for rate in rates:
        groups.setdefault(rate.model, []).append(rate)
    signals = []
    for model, group in sorted(groups.items()):
        applied = [rate for rate in group if rate.verified_at is not None]
        verified_at = min((rate.verified_at for rate in applied), default=None)
        if any(rate.verified_at > now for rate in applied):
            verified_at = None
        status = "unpriced" if not applied else "unverified" if verified_at is None else (
            "stale" if now - verified_at >= PRICE_VERIFICATION_MAX_AGE else "fresh"
        )
        verification = None if not applied else (
            "fetched" if any(rate.verification == "fetched" for rate in applied) else "manual"
        )
        signals.append(PricingVerificationSignal(
            model=model, canonical_model=group[0].canonical_model,
            status=status, verified_at=verified_at, verification=verification,
            missing_price=len(applied) < len(group),
        ))
    return signals


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys instead of silently discarding values."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate catalog JSON key: {key}")
        result[key] = value
    return result


def decode_pricing_json(content: str | bytes, *, parse_float: Callable[[str], Any] | None = None) -> Any:
    """Decode pricing input without silently accepting duplicate object keys (raises ValueError).

    ``parse_float`` as for ``json.loads``: ``Decimal`` keeps every published digit.
    """
    return json.loads(content, object_pairs_hook=_unique_object, parse_float=parse_float)


def parse_catalog(content: str | bytes) -> PricingCatalog:
    """A validated catalog from its JSON text (raises ValueError)."""
    return PricingCatalog.model_validate(decode_pricing_json(content))


def _bundled_catalog_path() -> Path:
    return Path(str(files("aiteam").joinpath("data", "openai_pricing.json")))


def bundled_catalog() -> PricingCatalog:
    """The catalog shipped with the package."""
    return parse_catalog(_bundled_catalog_path().read_text(encoding="utf-8"))


def local_catalog_path() -> Path:
    """Where the automatic refresh keeps its catalog (raises DataDirMissing without a data directory)."""
    return pricing_directory() / "openai_pricing.json"


_warned_local: tuple[str, int, int] | None = None


def _warn_invalid_local(path: Path, error: Exception) -> None:
    """Log an unusable local catalog once per state of the file, not once per read."""
    global _warned_local
    try:
        stat = path.stat()
        state = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        state = (str(path), -1, -1)
    if state != _warned_local:
        _warned_local = state
        logger.warning("Local price catalog %s is unusable, using the bundled one: %s", path,
                       type(error).__name__)


def choose_catalog(path: Path | None = None) -> PricingCatalogChoice:
    """The catalog to price with: explicit path > AITEAM_PRICING_CATALOG > local > bundled.

    The explicit and configured files raise when unreadable or invalid. The local
    file (written by the automatic refresh) is used only when it is valid and not
    older than the bundled catalog, so an upgrade with a newer bundled catalog takes
    over; otherwise the bundled catalog is used and the reason is reported.
    """
    if path is not None:
        return PricingCatalogChoice(catalog=parse_catalog(path.read_text(encoding="utf-8")), origin="explicit")
    if override := os.environ.get("AITEAM_PRICING_CATALOG"):
        return PricingCatalogChoice(catalog=parse_catalog(Path(override).read_text(encoding="utf-8")), origin="env")
    bundled = bundled_catalog()
    try:
        local_path = local_catalog_path()
    except FileNotFoundError:  # no data directory: nothing was ever refreshed here
        return PricingCatalogChoice(catalog=bundled, origin="bundled")
    try:
        local = parse_catalog(local_path.read_bytes())
    except FileNotFoundError:  # no refresh has written a catalog yet
        return PricingCatalogChoice(catalog=bundled, origin="bundled")
    except (OSError, ValueError) as exc:
        _warn_invalid_local(local_path, exc)
        return PricingCatalogChoice(catalog=bundled, origin="bundled", local_problem="invalid")
    if local.verified_at < bundled.verified_at:
        return PricingCatalogChoice(catalog=bundled, origin="bundled", local_problem="superseded")
    return PricingCatalogChoice(catalog=local, origin="local")


def catalog_files_state() -> tuple[tuple[str, tuple[int, int, int] | None], ...]:
    """The files ``choose_catalog`` reads without an explicit path, as they are now (None: none to read).

    While this stays the same, so does what it chooses; asking costs no parsing.
    """
    if override := os.environ.get("AITEAM_PRICING_CATALOG"):
        paths = [Path(override)]
    else:
        paths = [_bundled_catalog_path()]
        try:
            paths.append(local_catalog_path())
        except FileNotFoundError:  # no data directory
            pass
    return tuple((str(path), _file_state(path)) for path in paths)


def _file_state(path: Path) -> tuple[int, int, int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_ino, found.st_size, found.st_mtime_ns


def load_catalog(path: Path | None = None) -> PricingCatalog:
    """Read and validate the catalog in use (see ``choose_catalog``)."""
    return choose_catalog(path).catalog


def catalog_in_use(choice: PricingCatalogChoice) -> PricingCatalogInUse:
    """What a read priced with: the catalog's identity, origin and how its rates were verified.

    A catalog holding any fetched rate counts as fetched: an automatic refresh keeps
    the bundled records of the models LiteLLM does not list, and those alone are not
    what it was verified by.
    """
    catalog = choice.catalog
    fetched = any(rate_verification(record) == "fetched" for record in catalog.records)
    return PricingCatalogInUse(
        version=catalog.version, catalog_sha256=catalog_digest(catalog), verified_at=catalog.verified_at,
        origin=choice.origin, verification="fetched" if fetched else "manual", local_problem=choice.local_problem,
    )


def catalog_digest(catalog: PricingCatalog) -> str:
    """Hash canonical JSON of the validated catalog, including source metadata."""
    data = catalog.model_dump(mode="json")
    if not catalog.speed_modes:
        # Preserve the identity of historical catalogs predating optional speed metadata.
        data.pop("speed_modes")
    serialized = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def content_key(catalog: PricingCatalog) -> str:
    """What a catalog prices, without its version and verification times: equal keys price alike."""
    data = catalog.model_dump(mode="json", exclude={"version", "verified_at"})
    for record in data["records"]:
        record.pop("verified_at")
    for mode in data["speed_modes"]:
        mode.pop("verified_at")
    serialized = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def checked_again(catalog: PricingCatalog, earlier: PricingCatalog) -> bool:
    """Whether ``catalog`` is ``earlier`` checked again: the same version pricing alike, other check dates.

    The automatic check writes this when it finds the same prices (services/pricing_refresh.py);
    it is the same catalog in use, not one coming into use.
    """
    return catalog.version == earlier.version and content_key(catalog) == content_key(earlier)


def publication(built: PricingCatalog, current: PricingCatalog) -> tuple[PricingCatalog, bool]:
    """What a check that built ``built`` while ``current`` is in use writes, and whether the prices changed.

    The same prices keep ``current``'s version, so no new catalog comes into use and only the
    check dates move (``checked_again``). The automatic check (services/pricing_refresh.py) and
    the bundled table's refresh (scripts/refresh_bundled_pricing.py) both write this.
    """
    if content_key(built) == content_key(current):
        return built.model_copy(update={"version": current.version}), False
    return built, True


def catalog_text(catalog: BaseModel) -> str:
    """A price catalog as its file holds it: the bundled tables and the automatic check's local file alike."""
    return json.dumps(catalog.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"


def _precision(values: list[Decimal], extra_digits: int = 0) -> int:
    """Preserve all decimal places for positive sums and integer products."""
    nonzero = [value for value in values if value]
    if not nonzero:
        return 28
    return max(
        28,
        max(value.adjusted() for value in nonzero)
        - min(int(value.as_tuple().exponent) for value in nonzero)
        + extra_digits + len(str(len(values))) + 2,
    )


def exact_sum(values: Sequence[Decimal]) -> Decimal:
    """The sum of ``values`` with every decimal place kept, whatever the ambient context."""
    amounts = list(values)
    with localcontext() as context:
        context.prec = _precision(amounts)
        return sum(amounts, Decimal(0))


def _request_amount(line: PricingRequestLine, record: PricingRateRecord) -> Decimal:
    rates = record.rates
    components = [
        (line.input_tokens - line.cached_input_tokens - line.cache_write_input_tokens, rates.input),
        (line.cached_input_tokens, rates.cached_input),
        (line.cache_write_input_tokens, rates.cache_write),
        (line.output_tokens, rates.output),
    ]
    with localcontext() as context:
        context.prec = _precision(
            [rate for _, rate in components if rate is not None],
            max(len(str(tokens)) for tokens, _ in components),
        )
        amount = sum((Decimal(tokens) * rate for tokens, rate in components if rate is not None), Decimal(0))
        return amount / Decimal(1_000_000)


def resolve_model(model: str, catalog: PricingCatalog) -> str:
    """The model an alias stands for in ``catalog`` (the model itself when it is no alias)."""
    while model in catalog.aliases:
        model = catalog.aliases[model]
    return model


def quote_requests(request: PricingQuoteRequest, catalog: PricingCatalog) -> PricingQuoteResponse:
    """Price each request at its explicit tier and complete input context size.

    The catalog version is the pricing basis. Effective dates are retained as
    source metadata and are never inferred from the verification timestamp.
    """
    records: dict[str, list[PricingRateRecord]] = {}
    for record in catalog.records:
        records.setdefault(record.model, []).append(record)
    uncovered = {entry.model: entry.reason for entry in catalog.unpriced_models}
    items: list[PricingQuoteItem] = []
    missing_models: set[str] = set()
    for line in request.requests:
        canonical = resolve_model(line.model, catalog)
        tier = {"default": "standard", "priority": "fast"}.get(line.service_tier, line.service_tier)
        known_model = canonical in records or canonical in uncovered
        matched: PricingRateRecord | None = None
        amount: Decimal | None = None
        reason: str | None = None
        candidates = records.get(canonical, [])
        tier_candidates = [record for record in candidates if record.tier == tier]
        if not candidates:
            reason = uncovered.get(canonical, "model_not_in_catalog")
        elif not tier_candidates:
            reason = "service_tier_not_in_catalog"
        else:
            matched = next((record for record in tier_candidates if (
                record.min_input_tokens <= line.input_tokens
                and (record.max_input_tokens is None or line.input_tokens <= record.max_input_tokens)
            )), None)
            if matched is None:
                reason = "input_interval_not_in_catalog"
            elif line.cached_input_tokens and matched.rates.cached_input is None:
                reason = "cached_input_rate_not_in_catalog"
            elif line.cache_write_input_tokens and matched.rates.cache_write is None:
                reason = "cache_write_rate_not_in_catalog"
            else:
                amount = _request_amount(line, matched)
        if amount is None:
            missing_models.add(line.model)
        items.append(PricingQuoteItem(
            request_id=line.request_id, model=line.model,
            canonical_model=canonical if known_model else None,
            service_tier=line.service_tier, status="priced" if amount is not None else "unpriced",
            reason=reason, amount_usd=amount, rate_record=matched,
        ))
    amounts = [item.amount_usd for item in items if item.amount_usd is not None]
    subtotal = exact_sum(amounts)
    complete = len(amounts) == len(items)
    return PricingQuoteResponse(
        catalog_version=catalog.version, catalog_sha256=catalog_digest(catalog),
        verified_at=catalog.verified_at, request_count=len(items), priced_request_count=len(amounts),
        unpriced_request_count=len(items) - len(amounts), complete=complete,
        total_usd=subtotal if complete else None, priced_subtotal_usd=subtotal,
        items=items, missing_models=sorted(missing_models),
    )
