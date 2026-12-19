"""First-party Claude API equivalents for individual Claude Code requests."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256

from aiteam.atomic_write import write_text_atomically
from aiteam.clock import parse_utc
from aiteam.file_lock import lock_file
from aiteam.services.claude_tariff import (
    PUBLICATION_LOCK,
    Tariff,
    TariffHistory,
    bundled_catalog_bytes,
    catalog_directory,
    history,
)
from aiteam.services.pricing import decode_pricing_json
from aiteam.types import PricingCatalogInUse, PricingClaudeCatalog, PricingClaudeQuote, PricingClaudeRequest


def parse_catalog(content: str | bytes) -> PricingClaudeCatalog:
    """Validate an independent Claude catalog, including duplicate JSON keys."""
    return PricingClaudeCatalog.model_validate(decode_pricing_json(content))


def bundled_catalog() -> PricingClaudeCatalog:
    """Load the bundled catalog before quoting requests."""
    return parse_catalog(bundled_catalog_bytes())


def save_catalog(catalog: PricingClaudeCatalog, *, clock: Callable[[], datetime]) -> None:
    """Stamp the start while holding the lock, after checking prices, before publication."""
    folder = catalog_directory()
    folder.parent.mkdir(exist_ok=True)
    folder.mkdir(exist_ok=True)
    with lock_file(folder / PUBLICATION_LOCK, patience=1.0) as fd:
        if fd is None:
            raise OSError("another Claude price update is running")
        activated = clock().astimezone(UTC)
        active = catalog.model_copy(update={"in_use_from": activated})
        text = active.model_dump_json()
        stamp = activated.strftime("%Y%m%dT%H%M%S.%fZ")
        path = folder / f"{stamp}_{sha256(text.encode()).hexdigest()}.json"
        write_text_atomically(path, text, fsync=True)


def last_checked(prices: TariffHistory, last_success: datetime | None) -> datetime:
    """When the prices in use were last found current: from when they are in use, or a later check.

    A check that finds the same prices publishes nothing, so its time is the automatic check's
    last success (pricing_refresh state). An unreadable latest period was never checked.
    """
    start = parse_utc(prices.latest["in_use_from"])
    if start is None:
        raise ValueError("the Claude prices in use name no start")
    return last_success if last_success is not None and not prices.invalid and last_success > start else start


def catalog_in_use(*, last_success: datetime | None = None) -> PricingCatalogInUse:
    """Describe the currently published prices without depending on a Codex account.

    ``last_success``: the automatic check's last Claude success, which dates a check that found
    the same prices (``last_checked``).
    """
    prices = history()
    latest = PricingClaudeCatalog.model_validate(prices.latest)
    downloaded = prices.downloaded
    return PricingCatalogInUse(
        version=latest.version, catalog_sha256=sha256(latest.model_dump_json().encode()).hexdigest(),
        verified_at=last_checked(prices, last_success), origin="local" if downloaded else "bundled",
        verification="fetched" if downloaded else "manual", local_problem="invalid" if prices.invalid else None,
    )


def quote_request(request: PricingClaudeRequest, catalog: PricingClaudeCatalog) -> PricingClaudeQuote:
    """Quote one response using the supplied catalog, with no I/O."""
    layers = (
        request.input_tokens,
        request.output_tokens,
        request.cache_creation_input_tokens,
        request.cache_read_input_tokens,
    )
    result = Tariff(catalog.model_dump(mode="json")).quote(
        request.bucket_epoch, request.model, request.service_tier,
        layers, request.speed, request.ephemeral_5m_input_tokens, request.ephemeral_1h_input_tokens,
    )
    if isinstance(result, str):
        return PricingClaudeQuote(reason=result)
    return PricingClaudeQuote(amount_pico_usd=result.amount_pico_usd, rate_record=catalog.records[result.record_index])
