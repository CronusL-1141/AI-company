"""Read the package envelope and extract the shipped files without running them."""

from __future__ import annotations

import configparser
import json
import os
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from aiteam.desktop import layout
from aiteam.desktop.resources import digest
from desktop.bundle.assets import ROOT
from desktop.packaging import linux_package_version
from desktop.packaging.payload import native_arch


class AuditError(ValueError):
    """The installer cannot be verified as the requested release."""


@dataclass(frozen=True)
class Shell:
    product: str
    identifier: str
    binary: str

    @classmethod
    def from_checkout(cls) -> Shell:
        source = ROOT / "desktop" / "shell"
        config = json.loads((source / "tauri.conf.json").read_text(encoding="utf-8"))
        with (source / "Cargo.toml").open("rb") as stream:
            crate = tomllib.load(stream)
        return cls(config["productName"], config["identifier"], crate["package"]["name"])


def run(
    work: Path, *command: str, stdout: int | BinaryIO = subprocess.PIPE, extra_env: dict[str, str] | None = None,
) -> bytes:
    environment = reader_environment(work)
    if extra_env:
        environment.update(extra_env)
    try:
        result = subprocess.run(
            command, cwd=work, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
            env=environment, check=True, timeout=300,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip() if exc.stderr else ""
        raise AuditError(f"{Path(command[0]).name} exited with code {exc.returncode}: {detail}") from exc
    return result.stdout or b""


def reader_environment(work: Path) -> dict[str, str]:
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR") if name in os.environ}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA"), str(work)))
    env.update(LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def regular_tree(root: Path) -> dict[Path, int]:
    """Record logical file sizes and refuse links, reparse points, or special files."""
    files = {}
    pending = [root]
    while pending:
        path = pending.pop()
        metadata = path.lstat()
        if getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise AuditError(f"Unexpected reparse point: {path.relative_to(root)}")
        if stat.S_ISDIR(metadata.st_mode):
            pending.extend(path.iterdir())
        elif stat.S_ISREG(metadata.st_mode) and path != root:
            files[path.relative_to(root)] = metadata.st_size
        else:
            raise AuditError(f"Unexpected entry in package tree: {path.relative_to(root)}")
    return files


def _require_magic(installer: Path, magic: bytes, *, offset: int = 0) -> None:
    if installer.stat().st_size >= abs(offset):
        with installer.open("rb") as stream:
            stream.seek(offset, os.SEEK_END if offset < 0 else os.SEEK_SET)
            if stream.read(len(magic)) == magic:
                return
    raise AuditError(f"Unexpected installer format: {installer.name}")


def _read_only_mount(mount: Path) -> bool:
    return mount.is_mount() and bool(os.statvfs(mount).f_flag & os.ST_RDONLY)


def _macos_version(value: object, source: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*\.[0-9]+(?:\.[0-9]+)?", value):
        raise AuditError(f"Invalid macOS version in {source}: {value!r}")
    major, minor, *patch = map(int, value.split("."))
    return major, minor, patch[0] if patch else 0


def _macho_minimum(work: Path, path: Path) -> tuple[int, int, int]:
    # vtool reports each slice separately. A build command's SDK and linker version
    # describe the build machine, so read only its macOS deployment target.
    output = run(work, "/usr/bin/vtool", "-show-build", str(path)).decode("utf-8")
    slices = re.split(r"(?m)^.+:$", output)[1:]
    versions = []
    for section in slices:
        targets = []
        for command in re.split(r"(?m)^Load command [0-9]+$", section)[1:]:
            fields = dict(re.findall(r"(?m)^[ \t]+(\w+)[ \t]+(\S+)$", command))
            if fields.get("cmd") == "LC_BUILD_VERSION" and fields.get("platform") == "MACOS":
                targets.append(fields.get("minos"))
            elif fields.get("cmd") == "LC_VERSION_MIN_MACOSX":
                targets.append(fields.get("version"))
        if not targets:
            raise AuditError(f"Missing macOS deployment target in {path}")
        versions.extend(_macos_version(value, str(path)) for value in targets)
    if not versions:
        raise AuditError(f"Missing macOS deployment target in {path}")
    return max(versions)


def _check_macos_minimum(work: Path, app: Path, files: dict[Path, int], declared: object) -> None:
    minimum = _macos_version(declared, "LSMinimumSystemVersion")
    for relative in files:
        path = app / relative
        arch = native_arch(path)
        if arch and "Mach-O" in arch[0]:
            required = _macho_minimum(work, path)
            if required > minimum:
                version = ".".join(map(str, required))
                raise AuditError(f"LSMinimumSystemVersion {declared} is below {version} required by {relative}")


def _dmg(installer: Path, output: Path, work: Path, shell: Shell, version: str) -> tuple[Path, Path]:
    _require_magic(installer, b"koly", offset=-512)
    run(work, "/usr/bin/hdiutil", "verify", str(installer))
    mount = work / "mount"
    mount.mkdir()
    attached = False
    bundle = Path(f"{shell.product}.app")
    try:
        run(
            work, "/usr/bin/hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen",
            "-mountpoint", str(mount), str(installer),
        )
        attached = True
        if not _read_only_mount(mount):
            raise AuditError("Expected the DMG to be mounted read-only")
        app = mount / bundle
        files = regular_tree(app)
        with (app / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        for key, expected in (
            ("CFBundlePackageType", "APPL"), ("CFBundleIdentifier", shell.identifier),
            ("CFBundleShortVersionString", version), ("CFBundleExecutable", shell.binary),
        ):
            if info.get(key) != expected:
                raise AuditError(f"DMG {key}: expected {expected!r}, got {info.get(key)!r}")
        run(work, "/usr/bin/codesign", "--verify", "--strict", "--deep", str(app))
        _check_macos_minimum(work, app, files, info.get("LSMinimumSystemVersion"))
        shutil.copytree(app, output / bundle)
    finally:
        if attached or mount.is_mount():
            run(work, "/usr/bin/hdiutil", "detach", str(mount))
            if mount.is_mount():
                raise AuditError("DMG still mounted after detach")
    return bundle / "Contents/MacOS" / shell.binary, bundle / "Contents/Resources"


def _tar_member(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    if member.name.startswith("/") or not (member.isfile() or member.isdir()):
        raise AuditError(f"Unexpected DEB archive member: {member.name}")
    filtered = tarfile.data_filter(member, destination)
    assert filtered is not None
    return filtered


def _deb(installer: Path, output: Path, work: Path, version: str) -> str:
    _require_magic(installer, b"!<arch>\n")
    format_string = "${Package}\\n${Version}\\n${Architecture}\\n${Depends}\\n"
    fields = run(work, "dpkg-deb", "--show", f"--showformat={format_string}", str(installer))
    metadata = fields.decode("utf-8").splitlines()
    if len(metadata) != 4 or metadata[1:3] != [version, "amd64"]:
        raise AuditError(f"DEB metadata must report version {version} and architecture amd64: {metadata[:3]}")
    with (work / "data.tar").open("w+b") as stream:
        run(work, "dpkg-deb", "--fsys-tarfile", str(installer), stdout=stream)
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            archive.extractall(output, filter=_tar_member)
    return metadata[3]


def _rpm(installer: Path, output: Path, work: Path, version: str) -> str:
    _require_magic(installer, b"\xed\xab\xee\xdb")
    format_string = "%{NAME}\\n%{VERSION}\\n%{ARCH}\\n"
    metadata = run(work, "rpm", "-qp", "--queryformat", format_string, str(installer)).decode("utf-8").splitlines()
    if len(metadata) != 3 or metadata[1:] != [version, "x86_64"]:
        raise AuditError(f"RPM metadata must report version {version} and architecture x86_64: {metadata}")
    depends = run(work, "rpm", "-qp", "--requires", str(installer)).decode("utf-8")
    run(work, "bsdtar", "-xf", str(installer), "-C", str(output), "--no-same-owner", "--no-same-permissions")
    return depends


def _linux(kind: str, installer: Path, output: Path, work: Path, shell: Shell, version: str) -> tuple[Path, Path]:
    unpack = {"deb": _deb, "rpm": _rpm}[kind]
    dependencies = unpack(installer, output, work, linux_package_version(version))
    if kind == "deb":
        required = {"libc6", "libgcc-s1", "libwebkit2gtk-4.1-0", "libgtk-3-0", "x11-utils", "wayland-utils"}
        declared = {re.split(r"[\s(]", item.strip(), maxsplit=1)[0] for item in dependencies.split(",")}
    else:
        # Tauri declares the exact RPM shared-library capabilities. Preserve both ABI suffixes.
        required = {"glibc", "libgcc", "libwebkit2gtk-4.1.so.0()(64bit)", "libgtk-3.so.0()(64bit)",
                    "xdpyinfo", "wayland-utils"}
        declared = {line.split()[0] for line in dependencies.splitlines() if line.strip()}
    if missing := required - declared:
        raise AuditError(f"{kind.upper()} is missing system dependencies: {', '.join(sorted(missing))}")

    regular_tree(output)
    application = Path("usr/bin") / shell.binary
    entries = list((output / "usr/share/applications").glob("*.desktop"))
    if len(entries) != 1:
        raise AuditError(f"Expected one Linux desktop entry, found {len(entries)}")
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(entries[0].read_text(encoding="utf-8"))
    command = shlex.split(config.get("Desktop Entry", "Exec", fallback=""))
    if not command or command[0] not in {shell.binary, "/" + application.as_posix()}:
        raise AuditError("Linux desktop entry does not run the packaged application")
    return application, Path("usr/lib") / shell.product


# Tauri selects the offline installer by target and drops the architecture from its NSIS name.
_WEBVIEW2_NAME = "microsoftedgewebview2runtimeinstaller.exe"
_MIN_OFFLINE_WEBVIEW2 = 32 * 1024 * 1024
_NSIS_ARCHES = {("PE", 0x014C), ("PE", 0x8664)}


def _nsis_contents(work: Path, seven_zip: str, installer: Path) -> dict[Path, str]:
    output = run(work, seven_zip, "l", "-tNsis", "-slt", "-sccUTF-8", str(installer)).decode("utf-8")
    header, separator, table = output.replace("\r\n", "\n").partition("\n----------\n")
    if not separator or not re.search(r"^Type = Nsis$", header, re.MULTILINE):
        raise AuditError("Setup executable does not contain an NSIS archive")
    entries = {}
    for entry in re.findall(r"^Path = (.+)$", table, re.MULTILINE):
        relative = Path(entry.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts or ":" in entry or relative in entries:
            raise AuditError(f"Invalid or duplicate path in NSIS archive: {entry}")
        entries[relative] = entry
    return entries


def _check_webview2(relative: Path, root: Path) -> None:
    path = root / relative
    size = regular_tree(root).get(relative, 0)
    if size < _MIN_OFFLINE_WEBVIEW2 or native_arch(path) not in _NSIS_ARCHES:
        raise AuditError("NSIS archive is missing a valid offline WebView2 installer")


def _windows_version(work: Path, installer: Path, version: str) -> None:
    # Pass the input path as data, including paths that contain spaces or quotes.
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); "
        "[System.Diagnostics.FileVersionInfo]::GetVersionInfo($env:DESKTOP_AUDIT_INSTALLER).ProductVersion"
    )
    output = run(
        work, "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        command, extra_env={"DESKTOP_AUDIT_INSTALLER": str(installer)},
    ).decode("utf-8").strip()
    if output not in {version, version + ".0"}:
        raise AuditError(f"NSIS setup version: expected {version!r}, got {output!r}")


def _extract_nsis(work: Path, seven_zip: str, installer: Path, directory: Path, *entries: str) -> None:
    run(work, seven_zip, "x", "-tNsis", "-sccUTF-8", "-spd", "-y", f"-o{directory}", "--", str(installer), *entries)


def _nsis(
    installer: Path, output: Path, work: Path, shell: Shell, version: str,
    seven_zip: str, installed_root: Path | None,
) -> tuple[Path, Path]:
    if native_arch(installer) not in _NSIS_ARCHES:
        raise AuditError("Expected a PE setup executable containing an NSIS archive")
    entries = _nsis_contents(work, seven_zip, installer)
    webview = [entry for entry in entries if entry.name.lower() == _WEBVIEW2_NAME]
    if len(webview) != 1 or webview[0].parent != Path("$TEMP"):
        raise AuditError("NSIS archive must contain one offline WebView2 installer in $TEMP")
    _windows_version(work, installer, version)

    app_name = shell.binary + ".exe"
    app_roots = [root for root in (Path("."), Path("$INSTDIR")) if root / app_name in entries]
    if len(app_roots) != 1:
        raise AuditError("Could not locate the installed application layout in NSIS")
    app_root = app_roots[0]
    if installed_root is None:
        _extract_nsis(work, seven_zip, installer, output)
        _check_webview2(webview[0], output)
    else:
        _check_isolated_install(work, seven_zip, installer, installed_root, entries, webview[0], app_root, app_name)
        app_root = Path(".")
        shutil.copytree(installed_root, output, dirs_exist_ok=True)
    return app_root / app_name, app_root


def _check_isolated_install(
    work: Path, seven_zip: str, installer: Path, installed_root: Path, entries: dict[Path, str],
    webview: Path, app_root: Path, app_name: str,
) -> None:
    regular_tree(installed_root)
    control = work / "nsis-evidence"
    control.mkdir()
    version = layout.selected_version(installed_root / "payload").relative_to(installed_root)
    anchors = [Path(app_name), Path("payload/CURRENT"), version / "build.json", version / "resources.json"]
    archived = [app_root / path for path in anchors]
    if any(path not in entries for path in archived):
        raise AuditError("NSIS archive is missing the executable or current-build records")
    _extract_nsis(work, seven_zip, installer, control, *(entries[path] for path in [webview, *archived]))
    _check_webview2(webview, control)
    for path in anchors:
        if digest(control / app_root / path) != digest(installed_root / path):
            raise AuditError(f"Isolated install differs from NSIS archive: {path}")


def extract(
    kind: str, installer: Path, output: Path, work: Path, shell: Shell, version: str,
    seven_zip: str, installed_root: Path | None,
) -> tuple[Path, Path]:
    """Return the native executable and resource directory, relative to the extracted tree."""
    output.mkdir()
    if kind == "dmg":
        return _dmg(installer, output, work, shell, version)
    if kind == "nsis":
        return _nsis(installer, output, work, shell, version, seven_zip, installed_root)
    return _linux(kind, installer, output, work, shell, version)
