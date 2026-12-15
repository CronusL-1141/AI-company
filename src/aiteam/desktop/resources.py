"""Distribution asset integrity at build, unpack and explicit installation, never on ordinary startup."""

from __future__ import annotations

import hashlib
from pathlib import Path

from aiteam.desktop.layout import PackageError, read_object
from aiteam.services import managed_paths


class ResourceError(ValueError):
    """A release file is missing, inconsistent or unexpected."""


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files(folder: Path) -> dict[str, str]:
    if not folder.is_dir():
        raise ResourceError(f"Missing release directory: {folder}")
    result = {}
    for path in sorted(folder.rglob("*")):
        entry = managed_paths.inspect(folder, path)
        if entry.kind == "other" and path.is_dir():
            continue
        if entry.kind != "file" or entry.data is None:
            raise ResourceError(f"Invalid release resource ({entry.kind}): {path}")
        result[path.relative_to(folder).as_posix()] = hashlib.sha256(entry.data).hexdigest()
    return result


def compare(actual: dict, expected: dict) -> None:
    changes = [name for name in sorted(actual.keys() | expected.keys()) if actual.get(name) != expected.get(name)]
    if changes:
        raise ResourceError(f"发行资源不一致，请核对 {', '.join(changes[:10])}")


def inventory(version: Path) -> dict[str, str]:
    return {f"{group}/{name}": digest for group in ("materials", "dashboard")
            for name, digest in files(version / group).items()}


def verify_resources(version: Path) -> None:
    try:
        expected = read_object(version / "resources.json")
    except PackageError as exc:
        raise ResourceError(str(exc)) from exc
    compare(inventory(version), expected)
