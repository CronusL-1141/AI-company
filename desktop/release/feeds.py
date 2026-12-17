"""A single update document serves both the download page and the desktop updater."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from packaging.version import Version

from aiteam.clock import parse_utc, utc_now
from aiteam.desktop.downloads import INSTALLERS, TARGETS, package_filename, valid_version
from aiteam.desktop.layout import valid_build_id

from .manifest import load_candidate

PUBLIC = ("stable", "beta")
CHANNELS = ("rehearsal", *PUBLIC)
_FIELDS = {"schema", "version", "published_at", "schema_generation", "minimum_installer",
           "notes", "installers", "packages"}
_MAX_BYTES = 1024 * 1024
_UTC_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def key(channel: str) -> str:
    return f"update/{channel}.json"


def carriers(version: str) -> tuple[str, ...]:
    """The public channels that may offer this version. The first one is its own."""
    return ("beta",) if "-" in version else PUBLIC


def _unique(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate desktop manifest field")
    return data


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _check_file(entry: dict, filename: str, *, package: bool) -> None:
    fields = {"file", "bytes", "sha256"}
    if package:
        fields.update(("build_id", "unpacked_bytes"))
    if not isinstance(entry, dict) or set(entry) != fields or entry["file"] != filename:
        raise ValueError("Unexpected desktop manifest artifact")
    checksum = entry["sha256"]
    if not _positive(entry["bytes"]) or not isinstance(checksum, str) or not re.fullmatch("[0-9a-f]{64}", checksum):
        raise ValueError("Invalid desktop artifact size or digest")
    if package:
        build = entry["build_id"]
        if not _positive(entry["unpacked_bytes"]) or not isinstance(build, str) or not valid_build_id(build):
            raise ValueError("Invalid update build or unpacked size")


def decode(body: bytes) -> dict:
    """Check every field and fixed filename before using a local or archived document."""
    if len(body) > _MAX_BYTES:
        raise ValueError("Desktop manifest is too large")
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or set(data) != _FIELDS or not _positive(data["schema"]) or data["schema"] != 1:
        raise ValueError("Unknown desktop update format")
    version, minimum = data["version"], data["minimum_installer"]
    if not valid_version(version) or not valid_version(minimum) or Version(minimum) > Version(version):
        raise ValueError("Invalid desktop version or minimum installer")
    stamp = data["published_at"]
    if not isinstance(stamp, str) or not _UTC_STAMP.fullmatch(stamp) or parse_utc(stamp) is None:
        raise ValueError("Expected a UTC publication time")
    if not _positive(data["schema_generation"]) or not isinstance(data["notes"], str):
        raise ValueError("Invalid schema generation or update notes")
    packages, installers = data["packages"], data["installers"]
    if not isinstance(packages, dict) or set(packages) != set(TARGETS):
        raise ValueError("Expected all four update packages")
    if not isinstance(installers, dict) or set(installers) != {item.key for item in INSTALLERS}:
        raise ValueError("Expected all five installers")
    for target in TARGETS:
        _check_file(packages[target], package_filename(version, target), package=True)
    for item in INSTALLERS:
        _check_file(installers[item.key], item.filename(version), package=False)
    return data


def _document(folder: Path, *, minimum_installer: str, notes: str, published_at: str) -> dict:
    record = load_candidate(folder)
    return {
        "schema": 1, "version": record["version"], "published_at": published_at,
        "schema_generation": record["schema_generation"], "minimum_installer": minimum_installer, "notes": notes,
        "installers": {
            item["key"]: {"file": item["filename"], "bytes": item["installer_bytes"], "sha256": item["sha256"]}
            for item in record["installers"]
        },
        "packages": record["packages"],
    }


def verify_candidate(folder: Path, body: bytes) -> dict:
    data = decode(body)
    if data != _document(folder, minimum_installer=data["minimum_installer"], notes=data["notes"],
                         published_at=data["published_at"]):
        raise ValueError("The update manifest does not match the tested desktop candidate")
    return data


def prepare(
    folder: Path, output: Path, *, minimum_installer: str, notes: str, published_at: str | None = None,
) -> None:
    """Freeze all applicable channels once. A beta can never produce a stable offer."""
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(folder.resolve()):
        raise ValueError("Choose a new output directory outside the desktop candidate")
    stamp = published_at or utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    document = _document(folder, minimum_installer=minimum_installer, notes=notes, published_at=stamp)
    raw = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()
    decode(raw)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        stage = Path(work) / "feeds"
        stage.mkdir()
        for channel in ("rehearsal", *carriers(document["version"])):
            (stage / f"{channel}.json").write_bytes(raw)
        stage.rename(output)
