"""Create and verify program-only desktop updates from audited installer payloads."""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import tarfile
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from aiteam.desktop import layout, resources
from aiteam.desktop.downloads import TARGETS, valid_version

_CHUNK_SIZE = 64 * 1024
_METADATA_LIMIT = 4 * 1024 * 1024
_ZERO_BLOCK = bytes(tarfile.BLOCKSIZE)


class _XZStream:
    """Decode one checked XZ stream, including its footer, in bounded chunks."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=64 * 1024 * 1024)

    def read(self, size: int) -> bytes:
        while not self.decoder.eof:
            compressed = b""
            if self.decoder.needs_input:
                compressed = self.source.read(_CHUNK_SIZE)
                if not compressed:
                    raise lzma.LZMAError("Truncated XZ stream")
            decoded = self.decoder.decompress(compressed, max_length=size)
            if decoded:
                return decoded
        if self.decoder.check == lzma.CHECK_NONE:
            raise lzma.LZMAError("XZ stream has no integrity check")
        if self.decoder.unused_data or self.source.read(1):
            raise lzma.LZMAError("Unexpected data after XZ stream")
        return b""


class _ArchiveMember(tarfile.TarInfo):
    """Require valid headers, with only GNU long names as metadata extensions."""

    @classmethod
    def frombuf(cls, buf: bytes, encoding: str, errors: str) -> _ArchiveMember:
        member = super().frombuf(buf, encoding, errors)
        if member.type == tarfile.GNUTYPE_LONGNAME and 0 < member.size <= 16 * 1024:
            return member
        if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}:
            raise tarfile.ReadError(f"Unexpected update archive entry: {member.name}")
        if member.size < 0 or (member.isdir() and member.size) or member.mode & ~0o777:
            raise tarfile.ReadError(f"Invalid update archive member header: {member.name}")
        return member

    @classmethod
    def fromtarfile(cls, contents: tarfile.TarFile) -> _ArchiveMember:
        try:
            return super().fromtarfile(contents)
        except tarfile.EOFHeaderError:
            raise
        except (tarfile.HeaderError, RecursionError) as error:
            raise tarfile.ReadError("Malformed or missing tar header") from error


@dataclass(frozen=True)
class _Layout:
    target: str
    version: str
    build_id: str

    def __post_init__(self) -> None:
        if self.target not in TARGETS or not valid_version(self.version) or not layout.valid_build_id(self.build_id):
            raise ValueError("Invalid update archive version, target, or build ID")

    @property
    def windows(self) -> bool:
        return self.target.endswith("-windows-msvc")

    @property
    def launchers(self) -> tuple[str, ...]:
        suffix = ".exe" if self.windows else ""
        return tuple(name + suffix for name in layout.ENTRIES)

    @property
    def build_dir(self) -> str:
        return f"versions/{self.build_id}"

    @property
    def python(self) -> str:
        interpreter = "python.exe" if self.windows else "bin/python3.12"
        return f"{self.build_dir}/python/{interpreter}"

    def path_key(self, name: str) -> str:
        if self.windows:
            return name.casefold()
        if self.target.endswith("-apple-darwin"):
            return unicodedata.normalize("NFD", name).casefold()
        return name

    def check_records(self, records: dict[str, bytes]) -> dict:
        current = records["CURRENT"]
        if current.removesuffix(b"\r\n" if current.endswith(b"\r\n") else b"\n") != self.build_id.encode("ascii"):
            raise ValueError("Update archive CURRENT does not select the expected build")
        build = json.loads(records["build.json"])
        if (
            not isinstance(build, dict) or type(build.get("schema")) is not int or build["schema"] != 1
            or (build.get("version"), build.get("target"), build.get("build_id"))
            != (self.version, self.target, self.build_id)
        ):
            raise ValueError("Update archive build.json does not match the expected release")
        inventory = json.loads(records["resources.json"])
        if not isinstance(inventory, dict):
            raise ValueError("Invalid update resources.json")
        return inventory


def _normalize_header(member: tarfile.TarInfo) -> tarfile.TarInfo:
    if not (member.isfile() or member.isdir()):
        raise ValueError(f"Unexpected update payload entry: {member.name}")
    member.mode = 0o755 if member.isdir() else 0o644 | (member.mode & 0o111)
    member.uid = member.gid = member.mtime = 0
    member.uname = member.gname = ""
    return member


def _check_member_path(name: str, *, windows: bool) -> None:
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts) or any(
        char in "\\:" or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in name
    ):
        raise ValueError(f"Unsafe update archive path: {name!r}")
    if windows and (any(char in '<>"|?*' for char in name) or any(
        part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved() for part in parts
    )):
        raise ValueError(f"Unsafe Windows update archive path: {name!r}")


def _check_tree(names: dict[str, tuple[str, bool]], release: _Layout) -> None:
    required = {"CURRENT", *release.launchers, release.python} | {
        f"{release.build_dir}/{name}" for name in
        ("build.json", "resources.json", "dashboard/index.html", "materials/install.py")
    }
    for name, _ in names.values():
        parent = name.rpartition("/")[0]
        if parent and names.get(release.path_key(parent)) != (parent, True):
            raise ValueError(f"Missing update archive directory: {parent}")
    missing = sorted(name for name in required if names.get(release.path_key(name)) != (name, False))
    if missing:
        raise ValueError(f"Missing update archive files: {', '.join(missing)}")


def _read_payload(contents: tarfile.TarFile, release: _Layout) -> int:
    top_files = {"CURRENT", *release.launchers}
    executable = {*release.launchers, release.python}
    records = {"CURRENT": "CURRENT", **{
        f"{release.build_dir}/{name}": name for name in ("build.json", "resources.json")
    }}
    unpacked_bytes = 0
    metadata = {}
    inventory = {}
    names = {}
    for member in contents:
        name = member.name
        is_directory = member.isdir()
        _check_member_path(name, windows=release.windows)
        key = release.path_key(name)
        if key in names:
            raise ValueError(f"Duplicate update archive entry: {name}")
        if not (name in top_files or name in {"versions", release.build_dir}
                or name.startswith(release.build_dir + "/")):
            raise ValueError(f"Unexpected update archive path: {name}")
        names[key] = (name, is_directory)
        if is_directory:
            continue
        if name in executable and (not member.size or not release.windows and not member.mode & 0o111):
            raise ValueError(f"Invalid update archive executable: {name}")
        with contents.extractfile(member) as data:
            if name in records:
                limit = 130 if name == "CURRENT" else _METADATA_LIMIT
                if member.size > limit:
                    raise ValueError(f"Update archive record is too large: {name}")
                metadata[records[name]] = data.read()
            else:
                relative = name.removeprefix(release.build_dir + "/")
                if relative.startswith(("dashboard/", "materials/")):
                    inventory[relative] = hashlib.file_digest(data, "sha256").hexdigest()
                else:
                    while data.read(_CHUNK_SIZE):
                        pass
        unpacked_bytes += member.size

    _check_tree(names, release)
    resources.compare(inventory, release.check_records(metadata))
    return unpacked_bytes


def validate(path: Path, *, target: str, version: str, build_id: str) -> int:
    """Verify an update archive without extracting to disk and return logical file bytes."""
    release = _Layout(target, version, build_id)
    try:
        with path.open("rb") as source, tarfile.open(
            fileobj=_XZStream(source), mode="r|", tarinfo=_ArchiveMember, bufsize=_CHUNK_SIZE,
            encoding="utf-8",
        ) as contents:
            size = _read_payload(contents, release)
            # The tar reader stops on the first zero block. The writer adds a
            # second block and pads to a full record. Read through the XZ footer.
            if contents.fileobj.read(tarfile.BLOCKSIZE) != _ZERO_BLOCK:
                raise tarfile.ReadError("Missing tar end marker")
            padding = contents.fileobj.read(tarfile.RECORDSIZE)
            if len(padding) >= tarfile.RECORDSIZE or len(padding) % tarfile.BLOCKSIZE or any(padding):
                raise tarfile.ReadError("Invalid tar padding")
            return size
    except (tarfile.TarError, lzma.LZMAError, EOFError, UnicodeError) as error:
        raise ValueError(f"Invalid update archive: {error}") from error


def create(payload: Path, output: Path, *, target: str, version: str, build_id: str) -> int:
    """Publish a reproducible update archive of an already-audited installer payload."""
    from desktop.installer_check.media import regular_tree

    if output.resolve().is_relative_to(payload.resolve()) or output.exists() or output.is_symlink():
        raise ValueError("Choose a new update archive path outside the installer payload")
    source_bytes = sum(regular_tree(payload).values())
    with tempfile.TemporaryDirectory(prefix=".desktop-update-", dir=output.parent) as temporary:
        stage = Path(temporary) / "payload.tar.xz"
        with tarfile.open(stage, "w:xz", format=tarfile.GNU_FORMAT, encoding="utf-8", errors="strict") as contents:
            for path in sorted(payload.iterdir()):
                contents.add(path, arcname=path.name, filter=_normalize_header)
        unpacked = validate(stage, target=target, version=version, build_id=build_id)
        if unpacked != source_bytes:
            raise ValueError("Update payload size changed while archiving")
        os.link(stage, output)
    return unpacked
