"""Locations inside a release. This module does not load the API or open any database."""

from __future__ import annotations

import json
import os
import platform
import re
import sys
from pathlib import Path

from aiteam.dashboard_assets import dashboard_ready as dashboard_ready

ENTRIES = ("aiteam", "aiteam-app", "aiteam-host")
_RESERVED = {"current", "previous", "versions"}
_DEVICE = re.compile(r"(?:com[1-9]|lpt[1-9]|con|prn|aux|nul)", re.IGNORECASE)


class PackageError(RuntimeError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def valid_build_id(value: str) -> bool:
    """One portable directory name shared with the native launcher."""
    return bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
        and not value.endswith(".") and value.lower() not in _RESERVED
        and not _DEVICE.fullmatch(value.partition(".")[0])
    )


def user_root() -> Path:
    """Per-user program files, independent of the business data and host profiles."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AI Team OS" / "desktop"
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return local / "Programs" / "AI Team OS" / "desktop"
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    if not base.is_absolute():
        base = Path.home() / ".local" / "share"
    return base / "ai-team-os" / "desktop"


def executable(root: Path, entry: str) -> Path:
    if entry not in ENTRIES:
        raise ValueError(entry)
    return root / (entry + ".exe" if os.name == "nt" else entry)


def interpreter(version: Path) -> Path:
    return version / "python" / ("python.exe" if os.name == "nt" else "bin/python3.12")


def code_root(version: Path) -> Path:
    """Resolve the bundled interpreter's actual package without executing it."""
    from aiteam.runtime.import_roots import import_root

    python = interpreter(version)
    prefix = (version / "python").resolve()
    if (not python.is_file() or not os.access(python, os.X_OK) or not prefix.is_relative_to(version.resolve())
            or not python.resolve().is_relative_to(prefix)):
        raise PackageError("missing_python", f"找不到构建 {version.name} 的随包解释器。")
    code = import_root(python, {"PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"}, None)
    if not code or not code.is_relative_to(prefix) or not (code / "aiteam").resolve().is_relative_to(prefix):
        raise PackageError("missing_package", f"找不到构建 {version.name} 的 AI Team OS 程序，请修复安装。")
    return code


def launcher_version(command: Path, entry: str) -> Path | None:
    """Only a fixed launcher with an intact local CURRENT can establish a package registration."""
    from aiteam.services import managed_paths

    root = command.parent
    try:
        if not command.is_absolute() or command != executable(root, entry):
            return None
        managed_paths.check(root, command)
        managed_paths.check(root, root / "CURRENT")
        if command.is_file() and os.access(command, os.X_OK):
            return selected_version(root)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def launcher_code_root(command: Path, entry: str) -> Path | None:
    """Resolve the selected import root without running the launcher."""
    try:
        version = launcher_version(command, entry)
        return code_root(version) if version else None
    except (OSError, ValueError, RuntimeError):
        return None


def native_target() -> str:
    architecture = platform.machine().lower()
    cpu = {"arm64": "aarch64", "amd64": "x86_64"}.get(architecture, architecture)
    system = {"darwin": "apple-darwin", "win32": "pc-windows-msvc", "linux": "unknown-linux-gnu"}
    return f"{cpu}-{system.get(sys.platform, sys.platform)}"


def _version(root: Path, build_id: str) -> Path:
    if not root.is_absolute() or not valid_build_id(build_id):
        raise PackageError("invalid_pointer", "无法识别桌面版的构建号或程序目录。")
    version = root.resolve() / "versions" / build_id
    if not version.is_dir() or version.resolve() != version:
        raise PackageError("missing_build", f"找不到桌面版构建 {build_id}，请修复安装。")
    return version


def selected_version(root: Path, *, previous: bool = False) -> Path:
    marker = root / ("PREVIOUS" if previous else "CURRENT")
    try:
        value = marker.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise PackageError("missing_pointer", f"无法读取版本记录 {marker}。") from exc
    return _version(root, value.removesuffix("\r\n") if value.endswith("\r\n") else value.removesuffix("\n"))


def running_version() -> Path | None:
    """A running process never follows a later change of CURRENT."""
    root = os.environ.get("AITEAM_DESKTOP_ROOT")
    directory = os.environ.get("AITEAM_DESKTOP_VERSION_DIR")
    if not root and not directory:
        return None
    if root and directory:
        version = _version(Path(root), os.environ.get("AITEAM_BUILD_ID", ""))
        if Path(directory).resolve() == version:
            return version
    raise PackageError("invalid_layout", "桌面程序与运行中的构建目录不符，请修复安装。")


def read_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackageError("invalid_record", f"无法读取桌面版记录 {path}。") from exc
    if not isinstance(data, dict):
        raise PackageError("invalid_record", f"无法识别桌面版记录 {path}。")
    return data


def release_version(version: Path) -> str:
    """The published version of a release directory. Its build ID cannot be ordered."""
    return str(read_object(version / "build.json").get("version") or "")


def check_version(version: Path) -> dict:
    build = read_object(version / "build.json")
    if (build.get("schema") != 1 or build.get("build_id") != version.name
            or build.get("target") != native_target() or not build.get("version")
            or not str(build.get("python_version")).startswith("3.12.")):
        raise PackageError("invalid_build", f"桌面构建 {version.name} 与安装记录或当前平台不符。")
    python = interpreter(version)
    if not python.is_file() or not python.resolve().is_relative_to(version.resolve()) or not os.access(python, os.X_OK):
        raise PackageError("missing_python", f"未找到本机可用的随包 Python，位置为 {python}。")
    if not dashboard_ready(version / "dashboard"):
        raise PackageError("missing_dashboard", f"构建 {version.name} 缺少前端资源，请修复安装。")
    if not (version / "materials/install.py").is_file():
        raise PackageError("missing_materials", f"构建 {version.name} 缺少宿主接入文件，请修复安装。")
    return build
