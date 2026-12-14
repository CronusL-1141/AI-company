"""Resolve the service for a desktop window or its fixed HTTP connection."""

from __future__ import annotations

import os

from aiteam import runtime
from aiteam.runtime.registry import local_address
from aiteam.types import RuntimeCapability, RuntimeStatus


def connect(capability: RuntimeCapability, *, fixed: str = "") -> RuntimeStatus:
    """Manual addresses and older installations are never permission to replace an API."""
    operation = runtime.inspect if os.environ.get("AITEAM_API_URL") else runtime.ensure
    result = operation(url=fixed, capability=capability)
    if not result.ok or result.state != "running":
        raise runtime.RuntimeConflict(result.reason or "not_running", result.message or "本机服务尚未启动。")
    local_address(result.url)
    return result


def dashboard() -> dict:
    """The window needs a usable Dashboard, not just an open TCP socket."""
    status = connect("dashboard")
    return {"ok": True, "url": status.url.rstrip("/") + "/tasks", "message": status.message,
            "build_id": status.build_id, "reason": status.reason}
