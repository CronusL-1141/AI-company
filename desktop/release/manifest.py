"""Bind every installer to the same source, Dashboard and signing mode."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from aiteam.desktop.downloads import CHECKSUMS, INSTALLERS, MANIFEST, Installer, names
from aiteam.desktop.resources import digest, files


def _encode(payload: dict) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


@dataclass(frozen=True)
class Build:
    version: str
    revision: str
    signing: str
    dashboard_sha256: str

    def __post_init__(self) -> None:
        fields = (self.version, self.revision, self.signing, self.dashboard_sha256)
        if not all(isinstance(item, str) for item in fields):
            raise ValueError("Missing desktop build identity")
        if self.signing not in ("none", "release") or not re.fullmatch("[0-9a-f]{40}", self.revision):
            raise ValueError("Invalid signing mode or release commit")
        if not re.fullmatch("[0-9a-f]{64}", self.dashboard_sha256):
            raise ValueError("Invalid Dashboard digest")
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


def _checksums(folder: Path, entries: list[dict]) -> bytes:
    lines = [f"{item['sha256']}  {item['filename']}\n" for item in entries]
    lines.append(f"{digest(folder / MANIFEST)}  {MANIFEST}\n")
    return "".join(lines).encode("ascii")


def checked_target(directory: Path, target: str, build: Build) -> list[tuple[Path, dict]]:
    """Match the complete native result before either system installation or collection."""
    specs = [spec for spec in INSTALLERS if spec.target == target]
    if not specs:
        raise ValueError("Unknown desktop target")
    _require_files(directory, {name for spec in specs for name in (spec.filename(build.version), spec.key + ".json")})
    checked = []
    for spec in specs:
        path = directory / spec.filename(build.version)
        receipt = json.loads((directory / (spec.key + ".json")).read_bytes())
        if not isinstance(receipt, dict):
            raise ValueError(f"Invalid receipt for {spec.key}")
        entry = _entry(spec, build, path, receipt.get("unpacked_bytes"))
        if receipt != {**asdict(build), **entry}:
            raise ValueError(f"Different build or mismatched installer for {spec.key}")
        checked.append((path, entry))
    return checked


def collect(source: Path, output: Path, build: Build) -> None:
    """Collect all four native jobs without rebuilding or signing again."""
    if output.exists() or output.is_symlink():
        raise ValueError(f"Choose a new candidate output: {output}")
    targets = dict.fromkeys(spec.target for spec in INSTALLERS)
    if source.is_symlink() or {path.name for path in source.iterdir()} != {"desktop-" + target for target in targets}:
        raise ValueError("Expected one desktop build per native target")
    checked = [item for target in targets for item in checked_target(source / ("desktop-" + target), target, build)]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".collect-", dir=output.parent) as temporary:
        stage = Path(temporary) / "candidate"
        stage.mkdir()
        entries = []
        for path, entry in checked:
            shutil.copyfile(path, stage / path.name)
            entries.append(entry)
        (stage / MANIFEST).write_bytes(_encode({"schema": 1, **asdict(build), "installers": entries}))
        (stage / CHECKSUMS).write_bytes(_checksums(stage, entries))
        verify(stage, build)
        stage.rename(output)


def verify(folder: Path, build: Build) -> None:
    """Recompute every artifact hash, including after a download from the final release."""
    _require_files(folder, set(names(build.version)))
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
    if raw != _encode({"schema": 1, **asdict(build), "installers": checked}):
        raise ValueError("Desktop files do not match the frozen release")
    if (folder / CHECKSUMS).read_bytes() != _checksums(folder, checked):
        raise ValueError("Unexpected desktop checksum list")
