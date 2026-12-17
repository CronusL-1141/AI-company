"""Resolve the service for a desktop window or its fixed HTTP connection."""

from __future__ import annotations

import os

from aiteam import paths, runtime
from aiteam.desktop import SERVICE_START_TIMEOUT, install, layout
from aiteam.runtime.registry import local_address
from aiteam.types import RuntimeCapability, RuntimeStatus


def bind_program_data() -> None:
    """Use the installed program's original data location unless the caller selected another one."""
    version = layout.running_version()
    if not version or version.parents[1] != layout.user_root().resolve():
        return
    if paths.resolve_data_dir().mode != "env" and not os.environ.get("AITEAM_DB_PATH"):
        os.environ.update(install.bound_environment(version.parents[1]))


def connect(capability: RuntimeCapability, *, fixed: str = "", timeout: float | None = None) -> RuntimeStatus:
    """Manual addresses and older installations are never permission to replace an API."""
    manual = os.environ.get("AITEAM_API_URL")
    if manual:
        if fixed and local_address(manual) != local_address(fixed):
            raise runtime.RuntimeConflict("address_conflict", "显式 API 地址和宿主配置的端口不同，未更改连接。")
        result = runtime.inspect(url=manual, capability=capability)
    else:
        options = {} if timeout is None else {"timeout": timeout}
        result = runtime.ensure(url=fixed, capability=capability, desktop_client=True, **options)
    if not result.ok or result.state != "running":
        raise runtime.RuntimeConflict(result.reason or "not_running", result.message or "本机服务尚未启动。")
    local_address(result.url)
    return result


def dashboard() -> dict:
    """The window needs a usable Dashboard, not just an open TCP socket."""
    status = connect("dashboard", timeout=SERVICE_START_TIMEOUT)
    page = {"ok": True, "url": status.url.rstrip("/") + "/tasks", "message": status.message,
            "build_id": status.build_id, "reason": status.reason}
    if status.message and (status.reason or status.detail.get("legacy") or status.started):
        page["notice"] = status.message
    return page
