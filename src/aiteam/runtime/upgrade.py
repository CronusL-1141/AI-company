"""Identify an upgrade of the installation that owns a running service."""

from __future__ import annotations

import ast
import stat
from pathlib import Path

from packaging.version import InvalidVersion, Version

from aiteam.runtime import provider, registry
from aiteam.runtime.import_roots import module_literals
from aiteam.types import ContractMismatchReason, RuntimeProvider, RuntimeStatus


def _declared(path: Path, symbol: str) -> object | None:
    """The single literal *symbol* is assigned in another installation's module, without importing it."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        with path.open("rb") as stream:
            data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            return None
        tree = ast.parse(data.decode("utf-8"))
    except (OSError, ValueError, SyntaxError, RecursionError):
        return None
    values = module_literals(tree, symbol)
    return values[0] if values and len(values) == 1 else None


def package_version(code_root: Path) -> str:
    version = _declared(code_root / "aiteam" / "__init__.py", "__version__")
    return version if isinstance(version, str) else ""


def _generation(code_root: Path, symbol: str) -> int | None:
    generation = _declared(code_root / "aiteam" / "storage" / "schema_generation.py", symbol)
    return generation if type(generation) is int else None


def schema_generation(code_root: Path) -> int | None:
    """The database structure an installation writes (storage.schema_generation)."""
    return _generation(code_root, "SCHEMA_GENERATION")


def readable_generation(code_root: Path) -> int | None:
    """The highest database structure an installation opens. One that does not say (v1.19.0) opens what it writes."""
    readable = _generation(code_root, "READABLE_GENERATION")
    return schema_generation(code_root) if readable is None else readable


def contract_differs(live: RuntimeStatus) -> bool:
    """A verified service that can only identify itself to this program and handle a shutdown."""
    return not live.ok and live.reason == "contract_mismatch" and live.state == "running"


def service_too_old(live: RuntimeStatus) -> bool:
    return contract_differs(live) and live.detail.get("reason") == ContractMismatchReason.SERVICE_TOO_OLD


def _on_demand(live: RuntimeStatus) -> bool:
    return bool(live.state == "running" and live.manager == "on_demand" and not live.paused
                and (live.ok or service_too_old(live)))


def is_upgrade(version: str, running: str) -> bool | None:
    """None when either version cannot be ordered."""
    try:
        return Version(version) > Version(running)
    except InvalidVersion:
        return None


def strictly_newer(live: RuntimeStatus, target: RuntimeProvider, version: str) -> bool:
    """Repeat the ownership and version checks against the actual preflight result."""
    return (_on_demand(live) and provider.same(live.provider, target)
            and provider.same(provider.current(), target) and is_upgrade(version, live.version) is True)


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
    newer = is_upgrade(version, live.version)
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
