"""Probe a fixed API endpoint without following it onto another listener."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import quote
from urllib.request import Request

from aiteam import paths

if TYPE_CHECKING:
    from aiteam.types import ContractMismatch


@cache
def _opener(declare: bool):
    from aiteam.mcp.http_headers import FixedAddress

    return paths.api_opener(FixedAddress(), declare=declare)


def database_headers(db_path: str) -> dict[str, str]:
    """A local client may outlive the process that owned the port when it connected."""
    from aiteam.database_path import DATABASE_HEADER

    return {DATABASE_HEADER: quote(db_path, safe="")} if db_path else {}


def protocol_headers() -> dict[str, str]:
    """Client headers for HTTP transports that do not use the common opener."""
    return {paths.CONTRACT_HEADER: str(paths.API_CONTRACT)}


def with_local_client(refused: ContractMismatch) -> ContractMismatch:
    """Add facts only when this Python installation sent the rejected declaration."""
    if refused.declared != str(paths.API_CONTRACT):
        return refused
    import aiteam
    from aiteam.api.contract import installation_update, source_description
    from aiteam.runtime.provider import current

    source = current()
    detail = f"{refused.detail}本会话的客户端是 {aiteam.__version__}（{source_description(source)}）。"
    if refused.update == "client":
        detail += installation_update(source)
    return refused.model_copy(update={"detail": detail})


def refused_response(status: int, body: str | bytes) -> dict | None:
    """Keep the service's typed rejection alongside the line shared by all clients."""
    line = paths.contract_refusal(status, body)
    if line is None:
        return None
    from aiteam.types import ContractMismatch

    try:
        refused = ContractMismatch.model_validate_json(body)
    except ValueError:
        return {"success": False, "error": "contract_mismatch", "detail": line}
    refused = refused.model_copy(update={"detail": line})
    return with_local_client(refused).model_dump(mode="json")


def open_api(request: Request | str, timeout: float, *, declare: bool = True):
    return _opener(declare).open(request, timeout=timeout)
