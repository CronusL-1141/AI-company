"""Per-host recovery details for explicitly selected desktop integrations."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths
from aiteam.types import AdapterTarget


def _key(target: AdapterTarget, *, recorded: bool = False) -> tuple[Path, dict]:
    def physical_path(path: Path) -> str:
        # Recorded paths already denote physical folders. A replacement link must not redirect a removal.
        return os.path.normcase(str(path if recorded else path.resolve()))

    physical = physical_path(target.root)
    name = hashlib.sha256(os.fsencode(physical)).hexdigest()
    path = target.program_root / "profiles" / target.host / f"{name}.json"
    identity = {"schema": 1, "host": target.host, "root": physical}
    if target.global_config is not None:
        identity["global_config"] = physical_path(target.global_config)
    return path, identity


def read_state(target: AdapterTarget) -> dict:
    """Absent means no package receipt. A different MCP path or damaged record is never adopted."""
    return _read(target, *_key(target))


def forget(target: AdapterTarget, *, dry_run: bool) -> None:
    """Retire only the selected desktop receipt, without following or writing a host path."""
    path, identity = _key(target, recorded=True)
    _read(target, path, identity)
    if not dry_run:
        managed_paths.unlink(target.program_root, path, missing_ok=True)


def _read(target: AdapterTarget, path: Path, identity: dict) -> dict:
    current = managed_paths.inspect(target.program_root, path)
    if current.kind == "absent":
        return {}
    if current.kind == "file" and current.data:
        try:
            record = json.loads(current.data)
        except ValueError:
            record = None
        if (isinstance(record, dict) and record.get("identity") == identity
                and isinstance(record.get("state"), dict)):
            return record["state"]
    raise PackageError("profile_conflict", f"无法确认 {target.root} 的接入记录或 MCP 位置，请核对 {path}。")


def write_state(target: AdapterTarget, document: dict) -> None:
    """The program serializes operations. An empty state retires only this integration's receipt."""
    path, identity = _key(target)
    if read_state(target) == document:
        return
    if not target.program_root.is_dir():
        raise PackageError("missing_program", "请先安装桌面程序。")
    if not document:
        managed_paths.unlink(target.program_root, path, missing_ok=True)
        return
    payload = json.dumps({"identity": identity, "state": document}, indent=2, sort_keys=True)
    managed_paths.write_bytes(target.program_root, path, (payload + "\n").encode(), mode=0o600)
