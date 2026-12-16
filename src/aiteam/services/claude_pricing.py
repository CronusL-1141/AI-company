"""First-party Claude API equivalents for individual Claude Code requests."""

from aiteam.services.claude_tariff import Tariff, bundled_catalog_bytes
from aiteam.services.pricing import decode_pricing_json
from aiteam.types import PricingClaudeCatalog, PricingClaudeQuote, PricingClaudeRequest


def parse_catalog(content: str | bytes) -> PricingClaudeCatalog:
    """Validate an independent Claude catalog, including duplicate JSON keys."""
    return PricingClaudeCatalog.model_validate(decode_pricing_json(content))


def bundled_catalog() -> PricingClaudeCatalog:
    """Load the bundled catalog before quoting requests."""
    return parse_catalog(bundled_catalog_bytes())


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
