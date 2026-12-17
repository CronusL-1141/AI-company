"""Read the selected local API and its requested capability within one time budget."""

from __future__ import annotations

import json
import time
from http.client import HTTPException
from pathlib import Path
from typing import get_args
from urllib.error import HTTPError

import psutil
from pydantic import ValidationError

from aiteam.paths import API_CONTRACT, CONTRACT_REFUSED_STATUS
from aiteam.runtime import legacy, registry
from aiteam.runtime.registry import RuntimeConflict
from aiteam.runtime.transport import open_api, refused_response, with_local_client
from aiteam.types import (
    ContractMismatch,
    ContractWindow,
    RuntimeCapability,
    RuntimeManager,
    RuntimeProvider,
    RuntimeStatus,
)


def failure(reason: str, message: str, status: RuntimeStatus | None = None, **changes) -> RuntimeStatus:
    base = status or RuntimeStatus(ok=False, state="unavailable")
    return base.model_copy(update={"ok": False, "reason": reason, "message": message, **changes})


def incompatible(window: object, version: str, source: RuntimeProvider | None) -> ContractMismatch | None:
    """Use the service's decision rule for both a live listener and a proposed replacement."""
    from aiteam.api.contract import refusal

    try:
        accepted = ContractWindow.model_validate(window, strict=True)
        if not 1 <= accepted.oldest_client <= accepted.current:
            raise ValueError("invalid contract range")
    except ValueError as exc:
        message = f"服务 {version} 声明的接口范围无效，请检查提供服务的安装。"
        raise RuntimeConflict("contract_unverified", message) from exc
    denied = refusal(str(API_CONTRACT), None, accepted, service_version=version, provider=source)
    return with_local_client(denied) if denied else None


def _read(url: str, timeout: float) -> dict | None:
    """Transient transport failures retry. A refusal is an answer, never a free port."""
    if timeout <= 0:
        return None
    try:
        with open_api(url, timeout=timeout) as response:
            result = json.loads(response.read(64 * 1024))
            return result if isinstance(result, dict) else {}
    except HTTPError as exc:
        with exc:
            if exc.code == CONTRACT_REFUSED_STATUS:
                try:
                    refused = refused_response(exc.code, exc.read(64 * 1024))
                except (OSError, HTTPException):
                    refused = None
                if refused:
                    raise RuntimeConflict("contract_mismatch", refused["detail"], response=refused) from exc
                raise RuntimeConflict("contract_unverified", "本机服务拒绝了接口请求，未能读到修复指引。") from exc
            return None if exc.code >= 500 or exc.code == 429 else {}
    except (OSError, HTTPException):
        return None
    except ValueError:
        return {}


def _legacy_dashboard(url: str, timeout: float) -> bool | None:
    """An existing source API may predate the health response's Dashboard field."""
    from aiteam.dashboard_assets import page_assets

    deadline = time.monotonic() + timeout
    try:
        with open_api(url + "/tasks", timeout=max(timeout, 0.01)) as response:
            if response.headers.get_content_type() != "text/html":
                return False
            files = page_assets(response.read(64 * 1024).decode("utf-8"), include_icons=False)
        for name, kind in files.items():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with open_api(f"{url}/{name}", timeout=remaining) as entry:
                content = entry.headers.get_content_type()
                if kind == "script" and content not in ("application/javascript", "text/javascript"):
                    return False
                if kind == "style" and content != "text/css":
                    return False
                if not entry.read(1):
                    return False
        return bool(files)
    except HTTPError as exc:
        exc.close()
        return None if exc.code >= 500 or exc.code == 429 else False
    except (OSError, HTTPException):
        return None
    except ValueError:
        return False


def _capable(url: str, capability: RuntimeCapability, timeout: float, health: dict) -> bool | None:
    if capability == "api":
        return True
    if capability == "dashboard":
        return bool(health["dashboard"]) if "dashboard" in health else _legacy_dashboard(url, timeout)
    data = _read(url + "/api/mcp/http-readiness", timeout)
    if data is None:
        return None
    from aiteam.mcp.http_headers import supports_project_context

    return supports_project_context(data)


def unusable(url: str, timeout: float) -> str:
    """What keeps a service that already answers from being used, empty when nothing does.

    The health answer goes to every interface generation, so this also covers a service that refuses this client.
    """
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        health = _read(url + "/api/health?task_count=1", remaining)
        if health and type(health.get("task_count")) is int:
            return "" if _capable(url, "dashboard", remaining, health) else "没有可用的页面。"
        time.sleep(min(0.5, remaining))
    return "读不到任务数据。"


def _process_birth(pid: int | None) -> float | None:
    if not pid:
        return None
    try:
        return psutil.Process(pid).create_time()
    except (OSError, psutil.Error):
        return None


def _running(base: RuntimeStatus, info: dict, deadline: float) -> RuntimeStatus:
    db = Path(base.db_path)
    path = info.get("db_path")
    pid = info.get("pid")
    old_api = not isinstance(path, str) or not Path(path).is_absolute()
    if old_api:
        # A legacy data_dir cannot establish AITEAM_DB_PATH. Check the actual listener.
        pid = legacy.pid_on_port(db, base.port, deadline - time.monotonic())
        if not pid:
            return failure("ownership_unknown", f"无法确定 {base.url} 是否使用数据库 {db}，未接管。",
                           base, state="conflict")
    elif not registry.same_database(db, Path(path)):
        return failure("db_mismatch", f"{base.url} 使用数据库 {path}，当前指定的是 {db}。",
                       base, state="conflict", detail={"running_db_path": path})
    pid = pid if type(pid) is int and pid > 0 else None
    manager = info.get("manager")
    if manager not in get_args(RuntimeManager):
        manager = "external"
    if base.manager in ("center", "resident"):
        manager = base.manager
    try:
        owner = RuntimeProvider.model_validate(info["provider"]) if info.get("provider") else None
    except ValidationError:
        return failure("ownership_unknown", "服务返回的启动来源格式无效。", base, state="conflict")
    if old_api and pid and manager == "external" and not base.provider:
        owner = legacy.upgraded_provider(db, pid, base.url)
        if owner:
            manager = "on_demand"
    created = base.created_at if pid and pid == base.pid else None
    return base.model_copy(update={
        "state": "running", "ok": True, "version": str(info["version"]),
        "build_id": str(info.get("build_id") or ""), "db_path": str(db) if old_api else path,
        "pid": pid, "created_at": created or _process_birth(pid), "manager": manager, "provider": owner,
        "message": ("旧版服务尚未声明启动来源，请先更新原安装。" if old_api and not owner else ""),
        "reason": "", "detail": {"legacy": old_api},
    })


def answer(base: RuntimeStatus, capability: RuntimeCapability, deadline: float, *,
           probe_seconds: float = 1.0) -> RuntimeStatus | None:
    """Return None only if there was no recognizable API answer."""
    current = base
    try:
        info = _read(base.url + "/api/health", min(probe_seconds, deadline - time.monotonic()))
        if not info or info.get("status") != "ok" or not info.get("version"):
            return None
        current = _running(base, info, deadline)
        if not current.ok:
            return current
        if "contract" in info:
            denied = incompatible(info["contract"], current.version, current.provider)
            if denied:
                return failure(denied.error, denied.detail, current, detail=denied.model_dump(mode="json"))
            current.detail["contract"] = info["contract"]
        capable = _capable(base.url, capability, max(0.0, deadline - time.monotonic()), info)
        if capable is None:
            return failure("starting", "本机服务尚未完成能力检测。", current, state="starting")
        if not capable:
            return failure("capability_missing", f"当前服务不支持所需的 {capability} 能力，请检查安装版本。", current)
        return current
    except RuntimeConflict as exc:
        return failure(exc.reason, str(exc), current, state="conflict", detail=exc.detail.get("response", exc.detail))
