"""First-party Claude API equivalents for individual Claude Code requests."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256

from aiteam.atomic_write import write_text_atomically
from aiteam.file_lock import lock_file
from aiteam.services.claude_tariff import PUBLICATION_LOCK, Tariff, bundled_catalog_bytes, catalog_directory, history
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


def catalog_in_use() -> PricingCatalogInUse:
    """Describe the currently published prices without depending on a Codex account."""
    prices = history()
    latest = PricingClaudeCatalog.model_validate(prices.latest)
    downloaded = prices.downloaded
    return PricingCatalogInUse(
        version=latest.version, catalog_sha256=sha256(latest.model_dump_json().encode()).hexdigest(),
        verified_at=latest.in_use_from, origin="local" if downloaded else "bundled",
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
