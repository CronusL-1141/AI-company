"""Probe a fixed API endpoint without following it onto another listener."""

from __future__ import annotations

from functools import cache
from urllib.parse import quote
from urllib.request import Request

from aiteam import paths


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


def refused_response(status: int, body: str | bytes) -> dict | None:
    """Keep the service's typed rejection alongside the line shared by all clients."""
    line = paths.contract_refusal(status, body)
    if line is None:
        return None
    from aiteam.types import ContractMismatch

    try:
        result = ContractMismatch.model_validate_json(body).model_dump(mode="json")
    except ValueError:
        result = {"success": False, "error": "contract_mismatch"}
    result["detail"] = line
    return result


def open_api(request: Request | str, timeout: float, *, declare: bool = True):
    return _opener(declare).open(request, timeout=timeout)
