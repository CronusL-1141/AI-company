"""Bind every installer to the same source, Dashboard and signing mode."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from aiteam.desktop.downloads import (
    CHECKSUMS,
    INSTALLERS,
    MANIFEST,
    TARGETS,
    Installer,
    names,
    package_filename,
    valid_version,
)
from aiteam.desktop.resources import digest, files
from scripts.check_schema_generation import code_generation
from scripts.release_notes import read_version_sites

from . import archive


def checkout_version() -> str:
    """Check the same five versions as I2 without invoking any public release operations."""
    versions = read_version_sites()
    version = versions["pyproject.toml"]
    if not valid_version(version) or any(value != version for value in versions.values()):
        raise ValueError(f"Invalid or mismatched desktop versions: {versions}")
    return version


def _encode(payload: dict) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


@dataclass(frozen=True)
class Build:
    version: str
    revision: str
    signing: str
    dashboard_sha256: str
    schema_generation: int = field(default_factory=code_generation)

    def __post_init__(self) -> None:
        fields = (self.version, self.revision, self.signing, self.dashboard_sha256)
        if not all(isinstance(item, str) for item in fields):
            raise ValueError("Missing desktop build identity")
        if self.signing not in ("none", "release") or not re.fullmatch("[0-9a-f]{40}", self.revision):
            raise ValueError("Invalid signing mode or release commit")
        if not re.fullmatch("[0-9a-f]{64}", self.dashboard_sha256):
            raise ValueError("Invalid Dashboard digest")
        if type(self.schema_generation) is not int or self.schema_generation < 1:
            raise ValueError("Invalid desktop schema generation")
        names(self.version)

    def build_id(self, target: str, *, rehearsal: bool = False) -> str:
        """The directory name is short. The manifest retains the full build identity."""
        if target == "x86_64-pc-windows-msvc":
            # Eight case-insensitive characters for both builds, including the update rehearsal.
            key = _encode({**asdict(self), "target": target, "rehearsal": rehearsal})
            return base64.b32encode(hashlib.sha256(key).digest()[:5]).decode("ascii").lower()
        variant = hashlib.sha256(f"{self.signing}/{target}".encode()).hexdigest()[:4]
        return f"v{self.version}-{self.revision[:8]}-{variant}" + ("-next" if rehearsal else "")


def dashboard_digest(directory: Path) -> str:
    return hashlib.sha256(_encode(files(directory))).hexdigest()


def _require_files(folder: Path, expected: set[str]) -> None:
    if folder.is_symlink() or not folder.is_dir() or {p.name for p in folder.iterdir()} != expected:
        raise ValueError(f"Unexpected or missing candidate artifacts in {folder}")
    for name in expected:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular artifact: {name}")


def _entry(spec: Installer, build: Build, source: Path, unpacked_bytes: int) -> dict:
    size = source.stat().st_size
    if size <= 0 or type(unpacked_bytes) is not int or unpacked_bytes <= 0:
        raise ValueError(f"Invalid installer or unpacked size for {spec.key}")
    return {**asdict(spec), "filename": spec.filename(build.version), "build_id": build.build_id(spec.target),
            "sha256": digest(source), "installer_bytes": size, "unpacked_bytes": unpacked_bytes}


def record(folder: Path, spec: Installer, build: Build, installer: Path, *, unpacked_bytes: int) -> None:
    """Stage the exact bytes that passed the native checks, using a stable release filename."""
    name = spec.filename(build.version)
    path, receipt = folder / name, folder / (spec.key + ".json")
    if installer.is_symlink() or not installer.is_file() or path.exists() or receipt.exists():
        raise ValueError(f"Missing installer or duplicate result for {spec.key}")
    result = _entry(spec, build, installer, unpacked_bytes)
    shutil.copyfile(installer, path)
    if digest(path) != result["sha256"]:
        raise ValueError(f"Installer changed during staging: {spec.key}")
    receipt.write_bytes(_encode({**asdict(build), **result}))


def _package(path: Path, target: str, build: Build, unpacked_bytes: int) -> dict:
    return {
        "file": path.name, "build_id": build.build_id(target), "bytes": path.stat().st_size,
        "unpacked_bytes": unpacked_bytes, "sha256": digest(path),
    }


def record_package(folder: Path, target: str, build: Build, payload: Path) -> None:
    """One program update per target, made from the audited installer before it runs."""
    path = folder / package_filename(build.version, target)
    size = archive.create(payload, path, target=target, version=build.version, build_id=build.build_id(target))
    receipt = {**asdict(build), "target": target, **_package(path, target, build, size)}
    with (folder / "update.json").open("xb") as f:
        f.write(_encode(receipt))


def _checksums(folder: Path, entries: list[dict]) -> bytes:
    lines = [f"{item['sha256']}  {item['filename']}\n" for item in entries]
    lines.append(f"{digest(folder / MANIFEST)}  {MANIFEST}\n")
    return "".join(lines).encode("ascii")


def _checked_package(folder: Path, target: str, build: Build) -> dict:
    path = folder / package_filename(build.version, target)
    size = archive.validate(path, target=target, version=build.version, build_id=build.build_id(target))
    return _package(path, target, build, size)


def checked_target(directory: Path, target: str, build: Build) -> tuple[list[dict], dict]:
    """Match a complete native result before either system installation or collection."""
    specs = [spec for spec in INSTALLERS if spec.target == target]
    if not specs:
        raise ValueError("Unknown desktop target")
    expected = {name for spec in specs for name in (spec.filename(build.version), spec.key + ".json")}
    _require_files(directory, expected | {"update.json", package_filename(build.version, target)})
    package = _checked_package(directory, target, build)
    if (directory / "update.json").read_bytes() != _encode({**asdict(build), "target": target, **package}):
        raise ValueError(f"Different build or mismatched update for {target}")
    checked = []
    for spec in specs:
        path = directory / spec.filename(build.version)
        raw = (directory / (spec.key + ".json")).read_bytes()
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            raise ValueError(f"Invalid receipt for {spec.key}")
        entry = _entry(spec, build, path, receipt.get("unpacked_bytes"))
        if raw != _encode({**asdict(build), **entry}):
            raise ValueError(f"Different build or mismatched installer for {spec.key}")
        checked.append(entry)
    return checked, package


def _candidate(build: Build, installers: list[dict], packages: dict) -> bytes:
    return _encode({"schema": 2, **asdict(build), "installers": installers, "packages": packages})


def collect(source: Path, output: Path, build: Build) -> None:
    """Collect four native jobs, preserving each tested installer and each program archive."""
    if output.exists() or output.is_symlink():
        raise ValueError(f"Choose a new candidate output: {output}")
    if source.is_symlink() or {path.name for path in source.iterdir()} != {"desktop-" + target for target in TARGETS}:
        raise ValueError("Expected one desktop build per native target")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".collect-", dir=output.parent) as temporary:
        stage = Path(temporary) / "candidate"
        stage.mkdir()
        entries, packages = [], {}
        for target in TARGETS:
            directory = source / ("desktop-" + target)
            installers, package = checked_target(directory, target, build)
            for name in (package["file"], *(entry["filename"] for entry in installers)):
                shutil.copyfile(directory / name, stage / name)
            entries.extend(installers)
            packages[target] = package
        (stage / MANIFEST).write_bytes(_candidate(build, entries, packages))
        (stage / CHECKSUMS).write_bytes(_checksums(stage, entries))
        verify(stage, build)
        stage.rename(output)


def verify(folder: Path, build: Build, *, public_readback: bool = False) -> dict:
    """Verify every byte. Only a pinned public tag readback omits the four site-only updates."""
    expected = set(names(build.version))
    if not public_readback:
        expected.update(package_filename(build.version, target) for target in TARGETS)
    _require_files(folder, expected)
    raw = (folder / MANIFEST).read_bytes()
    record = json.loads(raw)
    entries = record.get("installers") if isinstance(record, dict) else None
    if not isinstance(entries, list) or len(entries) != len(INSTALLERS):
        raise ValueError("Expected five desktop installers")
    checked = []
    for spec, entry in zip(INSTALLERS, entries, strict=True):
        if not isinstance(entry, dict):
            raise ValueError("Malformed desktop artifact")
        path = folder / spec.filename(build.version)
        checked.append(_entry(spec, build, path, entry.get("unpacked_bytes")))
    packages = record.get("packages")
    if not isinstance(packages, dict) or set(packages) != set(TARGETS):
        raise ValueError("Expected four desktop updates")
    if not public_readback:
        packages = {target: _checked_package(folder, target, build) for target in TARGETS}
    if raw != _candidate(build, checked, packages):
        raise ValueError("Desktop files do not match the frozen release")
    if (folder / CHECKSUMS).read_bytes() != _checksums(folder, checked):
        raise ValueError("Unexpected desktop checksum list")
    return record


def load_candidate(folder: Path) -> dict:
    """Read a standalone native candidate, using the schema generation frozen in that build."""
    path = folder / MANIFEST
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Missing desktop candidate")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("Malformed desktop candidate")
    build = Build(data.get("version"), data.get("revision"), data.get("signing"), data.get("dashboard_sha256"),
                  data.get("schema_generation"))
    return verify(folder, build)
