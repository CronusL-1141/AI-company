"""Stage the runtime tree in the regular-file layout consumed by Tauri."""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from aiteam.desktop.layout import valid_build_id
from aiteam.desktop.resources import verify_resources


class PackagingError(RuntimeError):
    """A native candidate could not be prepared or built."""


_UNIVERSAL_MACHO = ("universal Mach-O", 0)
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")


def _copy_tree(source: Path, destination: Path, root: Path, parents: tuple[Path, ...] = ()) -> None:
    metadata = source.lstat()
    if stat.S_ISLNK(metadata.st_mode):
        if Path(os.readlink(source)).is_absolute():
            raise PackagingError(f"payload link must be relative: {source}")
        try:
            referent = source.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise PackagingError(f"invalid payload link {source}: {error}") from error
        if not referent.is_relative_to(root):
            raise PackagingError(f"payload link points outside the payload: {source}")
        source = referent
        metadata = source.lstat()
    if getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PackagingError(f"unexpected filesystem reparse point in payload: {source}")

    mode = metadata.st_mode
    if stat.S_ISDIR(mode):
        if source in parents:
            raise PackagingError(f"payload directory link has a cycle: {source}")
        destination.mkdir()
        for entry in source.iterdir():
            _copy_tree(entry, destination / entry.name, root, (*parents, source))
    elif stat.S_ISREG(mode):
        shutil.copyfile(source, destination)
        # Tauri uses regular-file copies and package builders use source execute bits.
        destination.chmod(0o755 if mode & 0o111 else 0o644)
    else:
        raise PackagingError(f"payload entry must be a regular file or directory: {source}")


def _read_pointer(root: Path, pointer: str) -> str:
    with (root / pointer).open("rb") as handle:
        value = handle.read(131).decode()
    value = value[:-2] if value.endswith("\r\n") else value.removesuffix("\n")
    if not valid_build_id(value):
        raise PackagingError(f"invalid {pointer}: expected a single valid build ID")
    return value


def _manifest(version_dir: Path, target: str) -> str:
    manifest = json.loads((version_dir / "build.json").read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema")) is not int
        or manifest["schema"] != 1
        or manifest.get("build_id") != version_dir.name
        or manifest.get("target") != target
    ):
        raise PackagingError(f"packaging manifest must match build {version_dir.name} and target {target}")
    version = manifest.get("version")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise PackagingError(f"invalid packaging version in {version_dir / 'build.json'}")
    python_version = manifest.get("python_version")
    if not isinstance(python_version, str) or not re.fullmatch(r"3\.12\.[0-9]+", python_version):
        raise PackagingError(f"expected a Python 3.12 version in {version_dir / 'build.json'}")
    for name in ("dashboard", "materials"):
        directory = version_dir / name
        if not directory.is_dir() or not any(directory.iterdir()):
            raise PackagingError(f"missing bundled {name} files in {version_dir}")
    verify_resources(version_dir)
    return version


def native_arch(path: Path) -> tuple[str, int] | None:
    """Read the native format and CPU from a packaged executable or library."""
    with path.open("rb") as handle:
        header = handle.read(64)
        magic = header[:4]
        if magic in {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"}:
            return _UNIVERSAL_MACHO
        if magic in {b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce"}:
            cpu = int.from_bytes(header[4:8], "little" if magic[0] in {0xCE, 0xCF} else "big")
            kind = "Mach-O" if magic in {b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"} else "Mach-O 32-bit"
            return kind, cpu
        if magic == b"\x7fELF":
            cpu = int.from_bytes(header[18:20], "little" if header[5:6] == b"\x01" else "big")
            return ("ELF" if header[4:6] == b"\x02\x01" else "ELF with an unsupported ABI"), cpu
        if header.startswith(b"MZ") and len(header) == 64:
            handle.seek(int.from_bytes(header[60:64], "little"))
            pe = handle.read(6)
            if pe.startswith(b"PE\0\0"):
                cpu = int.from_bytes(pe[4:6], "little")
                return "PE", cpu
    return None


def _thin_macho(root: Path, path: Path, target: str, binary_arch: tuple[str, int]) -> tuple[str, int]:
    architecture = target.split("-", 1)[0]
    machine = "arm64" if architecture == "aarch64" else architecture
    label = path.relative_to(root)
    with tempfile.TemporaryDirectory(prefix=".macho-", dir=path.parent) as scratch:
        thin = Path(scratch) / path.name
        try:
            subprocess.run(
                ["/usr/bin/lipo", "-thin", machine, str(path), "-output", str(thin)],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            raise PackagingError(f"cannot extract {machine} slice for {label}: {error.stderr.strip()}") from error
        arch = native_arch(thin)
        if arch != binary_arch:
            raise PackagingError(f"wrong architecture after extracting {label}: expected {target}, got {arch}")
        shutil.copymode(path, thin)
        thin.replace(path)
    return arch


def _runtime_code(
    root: Path, version_dirs: tuple[Path, ...], target: str, binary_arch: tuple[str, int],
    *, include_windows_code: bool,
) -> tuple[Path, ...]:
    file_type = binary_arch[0]
    windows = file_type == "PE"
    suffix = ".exe" if windows else ""
    interpreter = "python.exe" if windows else "bin/python3.12"
    launchers = [root / f"{name}{suffix}" for name in ("aiteam", "aiteam-app", "aiteam-host")]
    required = set(launchers) | {directory / "python" / interpreter for directory in version_dirs}
    for path in sorted(required):
        if not path.is_file():
            raise PackagingError(f"missing packaged executable: {path}")
        if not windows and not path.stat().st_mode & 0o111:
            raise PackagingError(f"packaged executable must have execute permission: {path}")

    code = []
    collect_code = file_type == "Mach-O" or (windows and include_windows_code)
    paths = [*launchers, *(p for directory in version_dirs for p in (directory / "python").rglob("*") if p.is_file())]
    for path in paths:
        # pip ships foreign PE launchers as templates, including on POSIX.
        if path.parent.parts[-3:] == ("pip", "_vendor", "distlib") and path.suffix == ".exe":
            continue
        arch = native_arch(path)
        if file_type == "Mach-O" and arch == _UNIVERSAL_MACHO:
            arch = _thin_macho(root, path, target, binary_arch)
        if (arch is not None or path in required) and arch != binary_arch:
            raise PackagingError(f"wrong architecture for {path.relative_to(root)}: expected {target}, got {arch}")
        if collect_code and arch is not None:
            code.append(path.relative_to(root))
    return tuple(code)


def prepare_payload(
    source: Path, stage: Path, target: str, binary_arch: tuple[str, int], *, include_windows_code: bool = False,
) -> tuple[str, tuple[Path, ...]]:
    """Copy payload-contained links as regular files and check selected runtime metadata."""
    if not source.is_dir():
        raise PackagingError(f"payload must be a directory: {source}")
    _copy_tree(source, stage, source)
    current = _read_pointer(stage, "CURRENT")
    versions = tuple(sorted(directory for directory in (stage / "versions").iterdir() if directory.is_dir()))
    releases = {directory.name: _manifest(directory, target) for directory in versions}
    builds = [current]
    if (stage / "PREVIOUS").exists():
        builds.append(_read_pointer(stage, "PREVIOUS"))
    for build_id in builds:
        if build_id not in releases:
            raise PackagingError(f"missing packaged version: {build_id}")
    code = _runtime_code(stage, versions, target, binary_arch, include_windows_code=include_windows_code)
    return releases[current], code
