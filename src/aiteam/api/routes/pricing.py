"""Independent API-equivalent pricing; never reads usage databases or credentials."""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Request

from aiteam.services import pricing_refresh
from aiteam.services.pricing import catalog_digest, decode_pricing_json, load_catalog, quote_requests
from aiteam.types import PricingAutoUpdateSwitch, PricingCatalog, PricingQuoteRequest, RouteSurface

router = APIRouter(prefix="/api/pricing", tags=["pricing"])
# Sync face of these routes (aiteam.sync.surface): Static price catalog and arithmetic.
ROUTE_SURFACE = RouteSurface.local()
CATALOG_UNAVAILABLE = "价格目录不可用；请校验已配置目录后重试"


def _catalog() -> PricingCatalog:
    try:
        return load_catalog()
    except (OSError, ValueError) as exc:
        # Do not leak server paths or a caller-supplied malformed catalog body.
        raise HTTPException(503, detail=CATALOG_UNAVAILABLE) from exc


@router.get("/catalog")
def get_catalog() -> dict:
    """Return the active rate card and its content identity, without refreshing remotely."""
    catalog = _catalog()
    return {
        "success": True,
        "data": {"catalog": catalog.model_dump(mode="json"), "catalog_sha256": catalog_digest(catalog)},
    }


def _unique_json_keys(detail: str) -> Callable[[Request], Awaitable[None]]:
    """A dependency refusing a body that is not JSON or repeats a key (FastAPI would keep the last value)."""

    async def check(request: Request) -> None:
        try:
            decode_pricing_json(await request.body())
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(422, detail=detail) from exc

    return check


_validate_json_keys = _unique_json_keys("报价 JSON 无效或包含重复字段；请逐项保留所有请求")
_validate_switch_keys = _unique_json_keys("开关 JSON 无效或包含重复字段")


@router.post("/quote", dependencies=[Depends(_validate_json_keys)])
def quote(request: PricingQuoteRequest) -> dict:
    """Recompute submitted requests against the active catalog; no ledger writes."""
    result = quote_requests(request, _catalog())
    return {"success": True, "data": result.model_dump(mode="json")}


@router.get("/auto-update")
async def get_auto_update() -> dict:
    """The automatic refresh of the price catalog from LiteLLM's public price table: the switch,
    and the last attempt (when it started, its outcome and error code, together) and last success.
    The catalog an account read priced with comes with that read (GET /api/account-usage/{key})."""
    return {"success": True, "data": (await pricing_refresh.auto_update_state()).model_dump(mode="json")}


@router.put("/auto-update", dependencies=[Depends(_validate_switch_keys)])
async def put_auto_update(switch: PricingAutoUpdateSwitch) -> dict:
    """Turn the automatic catalog refresh on or off. Off stops a refresh under way (its download
    is killed) and fetches nothing more; a catalog a refresh already wrote stays in use. Answers like GET."""
    try:
        state = await pricing_refresh.set_enabled(switch.enabled)
    except OSError as exc:
        raise HTTPException(503, detail="自动更新开关没能保存：OS 数据目录不可写") from exc
    return {"success": True, "data": state.model_dump(mode="json")}
