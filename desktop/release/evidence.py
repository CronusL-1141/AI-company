"""Validate the maintainer's platform records against the selected five artifacts."""

from __future__ import annotations

import json
import re
from pathlib import Path

from aiteam import __version__
from aiteam.desktop.downloads import INSTALLERS, MANIFEST
from aiteam.desktop.resources import digest

from . import manifest

CHECKS = frozenset({
    "clean_install", "previous_release", "window_and_browser", "cli_and_mcp", "running_build",
    "claude_code", "codex", "login", "terminal", "rollback", "uninstall",
})


def _text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing platform evidence: {key}")
    return value


def _platform(record: dict, key: str) -> None:
    if not isinstance(record, dict):
        raise ValueError(f"Missing native evidence for {key}")
    for field in ("system", "evidence", "restart_and_trust"):
        _text(record, field)
    prior = _text(record, "previous")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", prior) or (
        tuple(map(int, prior[1:].split("."))) >= tuple(map(int, __version__.split(".")))
    ):
        raise ValueError(f"Expected an older release tag for {key}")
    passed = record.get("passed")
    if not isinstance(passed, list) or not all(isinstance(value, str) for value in passed) or set(passed) != CHECKS:
        raise ValueError(f"Incomplete desktop acceptance for {key}")


def validate(record: dict, tag: str) -> int:
    """These are declared results. The referenced native tests still need human review."""
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Desktop release evidence requires a stable tag")
    if not isinstance(record, dict) or record.get("tag") != tag or tag != "v" + __version__:
        raise ValueError("Desktop acceptance names a different tag")
    run_id = record.get("run_id")
    if type(run_id) is not int or run_id < 1 or not re.fullmatch("[0-9a-f]{64}", _text(record, "manifest_sha256")):
        raise ValueError("Invalid desktop candidate selection")
    proofs = record.get("proofs")
    if not isinstance(proofs, dict) or set(proofs) != {spec.key for spec in INSTALLERS}:
        raise ValueError("Native results are required for each installer")
    for key, platform in proofs.items():
        _platform(platform, key)
    return run_id


def verify(folder: Path, record: dict, *, revision: str, tag: str, public_readback: bool = False) -> None:
    validate(record, tag)
    index = folder / MANIFEST
    if not index.is_file() or index.is_symlink() or digest(index) != record["manifest_sha256"]:
        raise ValueError("The downloaded desktop manifest differs from the accepted one")
    data = json.loads(index.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("Invalid release manifest")
    expected = manifest.Build(__version__, revision, data.get("signing"), data.get("dashboard_sha256"))
    manifest.verify(folder, expected, public_readback=public_readback)
