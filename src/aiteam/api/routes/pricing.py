"""Independent API-equivalent pricing; never reads usage databases or credentials."""

import asyncio
import os

from fastapi import APIRouter, Depends, HTTPException, Request

from aiteam.api.schemas import APIResponse
from aiteam.services import claude_pricing, pricing, pricing_refresh
from aiteam.services.pricing import catalog_digest, decode_pricing_json, load_catalog, quote_requests
from aiteam.types import PricingAutoUpdate, PricingCatalog, PricingQuoteRequest, RouteSurface

router = APIRouter(prefix="/api/pricing", tags=["pricing"])
# Sync face of these routes (aiteam.sync.surface): Static price catalog and arithmetic.
ROUTE_SURFACE = RouteSurface.local()


def _catalog() -> PricingCatalog:
    try:
        return load_catalog()
    except (OSError, ValueError) as exc:
        # Do not leak server paths or a caller-supplied malformed catalog body.
        raise HTTPException(503, detail="价格目录不可用；请校验已配置目录后重试") from exc


@router.get("/catalog")
def get_catalog() -> dict:
    """Return the active rate card and its content identity, without refreshing remotely."""
    catalog = _catalog()
    return {
        "success": True,
        "data": {"catalog": catalog.model_dump(mode="json"), "catalog_sha256": catalog_digest(catalog)},
    }


async def _validate_json_keys(request: Request) -> None:
    """Reject repeated keys before the quote request can silently discard a value."""
    try:
        decode_pricing_json(await request.body())
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(422, detail="报价 JSON 无效或包含重复字段；请逐项保留所有请求") from exc


@router.post("/quote", dependencies=[Depends(_validate_json_keys)])
def quote(request: PricingQuoteRequest) -> dict:
    """Recompute submitted requests against the active catalog; no ledger writes."""
    result = quote_requests(request, _catalog())
    return {"success": True, "data": result.model_dump(mode="json")}


def _status() -> dict:
    """Read each catalog independently. No account, network check or quota capture is needed."""
    state = pricing_refresh.read_state()
    try:
        codex = pricing.catalog_in_use(pricing.choose_catalog())
    except (OSError, ValueError):
        codex = None
    try:
        claude = claude_pricing.catalog_in_use(last_success=state.claude_last_success_at)
    except (OSError, ValueError):
        claude = None
    current = state.model_copy(update={
        "configured": bool(os.environ.get("AITEAM_PRICING_CATALOG")),
        "codex_catalog": codex, "claude_catalog": claude,
    })
    return {"success": True, "data": current.model_dump(mode="json")}


@router.get("/auto-update", response_model=APIResponse[PricingAutoUpdate], response_model_exclude_unset=True)
async def get_auto_update() -> dict:
    """Show the catalogs in use and both results of the last automatic price check."""
    return await asyncio.to_thread(_status)
