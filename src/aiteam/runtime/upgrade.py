"""Identify an upgrade of the installation that owns a running service."""

from __future__ import annotations

import ast
import stat
from pathlib import Path

from packaging.version import InvalidVersion, Version

from aiteam.runtime import provider, registry
from aiteam.runtime.import_roots import module_literals
from aiteam.types import ContractMismatchReason, RuntimeProvider, RuntimeStatus


def package_version(code_root: Path) -> str:
    """Read a single literal version without importing another installation."""
    path = code_root / "aiteam" / "__init__.py"
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return ""
        with path.open("rb") as stream:
            data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            return ""
        tree = ast.parse(data.decode("utf-8"))
    except (OSError, ValueError, SyntaxError, RecursionError):
        return ""
    versions = module_literals(tree, "__version__")
    if not versions or len(versions) != 1 or not isinstance(versions[0], str):
        return ""
    return versions[0]


def service_too_old(live: RuntimeStatus) -> bool:
    """The old service can still identify itself and handle a verified shutdown."""
    return (not live.ok and live.reason == "contract_mismatch" and live.state == "running"
            and live.detail.get("reason") == ContractMismatchReason.SERVICE_TOO_OLD)


def _on_demand(live: RuntimeStatus) -> bool:
    return bool(live.state == "running" and live.manager == "on_demand" and not live.paused
                and (live.ok or service_too_old(live)))


def _is_upgrade(version: str, running: str) -> bool | None:
    try:
        return Version(version) > Version(running)
    except InvalidVersion:
        return None


def strictly_newer(live: RuntimeStatus, target: RuntimeProvider, version: str) -> bool:
    """Repeat the ownership and version checks against the actual preflight result."""
    return (_on_demand(live) and provider.same(live.provider, target)
            and provider.same(provider.current(), target) and _is_upgrade(version, live.version) is True)


def pending_version(live: RuntimeStatus, registered: RuntimeStatus | None) -> str | None:
    """The newer candidate, an empty string if ineligible, or None for unavailable data."""
    if not _on_demand(live) or not live.provider:
        return ""
    if registered and (registered.paused or registered.manager in ("resident", "center")):
        return ""
    if registered and registered.provider:
        if not provider.same(registered.provider, live.provider):
            return ""
    elif not live.detail.get("legacy"):
        return ""
    caller = provider.current()
    if not provider.same(caller, live.provider):
        return ""
    version = package_version(Path(caller.code_root))
    newer = _is_upgrade(version, live.version)
    if newer is None:
        return None
    return version if newer else ""


def available_version(db: Path, live: RuntimeStatus) -> str | None:
    """Look up the actual selection. An address alone never establishes ownership."""
    if not _on_demand(live):
        return ""
    return pending_version(live, registry.load(db))


def busy_message(old: str, new: str, count: int) -> str:
    return (f"本机服务还在运行 {old}，有 {count} 个会话在工作，没有重启。"
            f"空闲后重开会话会自动换成 {new}，也可以运行 aiteam service restart。")
