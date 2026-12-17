"""The versioned program files. Mutations run under the caller's installation lock."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path

from aiteam.desktop import _native_entry, layout, resources
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths

_LAUNCHERS = ".launchers"


def _checked(root: Path, path: Path) -> bool:
    try:
        return managed_paths.metadata(root.parent, path) is not None
    except managed_paths.LinkedPathError as exc:
        raise PackageError("linked_path", f"程序路径包含链接 {managed_paths.describe_link(exc.link)}。") from exc


def _pointer(root: Path, name: str, *, optional: bool = False) -> str | None:
    path = root / name
    _checked(root, path)
    seen = managed_paths.inspect(root, path, limit=130)
    if seen.kind == "absent" and optional:
        return None
    if seen.kind == "file":
        value = seen.data.removesuffix(b"\r\n") if seen.data.endswith(b"\r\n") else seen.data.removesuffix(b"\n")
        if value.isascii() and layout.valid_build_id(value.decode("ascii")):
            return value.decode("ascii")
    raise PackageError("invalid_pointer", f"无法读取有效的版本记录 {path}。")


def _build_id(build_id: str | None) -> str:
    if not isinstance(build_id, str) or not layout.valid_build_id(build_id):
        raise PackageError("invalid_build", "无法识别桌面版的构建号。")
    return build_id


def _version_dir(root: Path, build_id: str | None) -> Path:
    version = root / "versions" / _build_id(build_id)
    _checked(root, version)
    if not version.is_dir():
        raise PackageError("missing_build", f"找不到桌面版构建 {build_id}。")
    return version


def _tree(version: Path, folder: Path) -> Iterator[tuple[Path, int, str | None]]:
    for path in folder.iterdir():
        member = managed_paths.member_metadata(version, path)
        if member is None:
            raise PackageError("invalid_resource", f"发行文件已丢失 {path}。")
        info, name = member
        mode = info.st_mode
        if name is not None:
            python = version / "python"
            link = Path(name)
            try:
                target = path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise PackageError("linked_path", f"发行文件包含无法解析的链接 {path}。") from exc
            # A raw build can contain relative links within its own CPython runtime.
            if (link.is_absolute() or not path.is_relative_to(python) or not target.is_relative_to(python)
                    or target in path.parents or not (target.is_file() or target.is_dir())):
                raise PackageError("linked_path", f"发行文件包含不允许的链接 {path}。")
        elif not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise PackageError("invalid_resource", f"发行文件或目录不可用 {path}。")
        yield path, mode, name
        if stat.S_ISDIR(mode):
            yield from _tree(version, path)


def _entry(path: Path, target: str) -> None:
    if not path.is_file() or not os.access(path, os.X_OK) or not _native_entry.matches(path, target):
        raise PackageError("invalid_executable", f"找不到与当前平台匹配的可执行文件 {path}。")


def _check_version(version: Path) -> None:
    # Walk before reading any manifest or resource so those reads stay within the version.
    for _ in _tree(version, version):
        pass
    build = layout.check_version(version)
    _entry(layout.interpreter(version), build["target"])
    try:
        resources.verify_resources(version)
    except resources.ResourceError as exc:
        raise PackageError("changed_resources", str(exc)) from exc


def _check_launchers(folder: Path) -> None:
    target = layout.native_target()
    for name in layout.ENTRIES:
        entry = layout.executable(folder, name)
        _checked(folder, entry)
        _entry(entry, target)


def inspect_payload(seed: Path) -> Path:
    """Validate the selected payload and its three native launchers without running them."""
    try:
        seed = seed.resolve(strict=True)
        version = _version_dir(seed, _pointer(seed, "CURRENT"))
        if _checked(version, version / _LAUNCHERS):
            raise PackageError("invalid_resource", f"发行构建 {version.name} 包含安装专用目录。")
        _check_version(version)
        _check_launchers(seed)
        return version
    except PackageError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PackageError("unreadable_payload", f"无法读取桌面版发行载荷 {seed}。") from exc


def _install_root(root: Path) -> Path:
    root = root.parent.resolve() / root.name
    _checked(root, root)
    return root


def _file_identity(path: Path, mode: int) -> tuple[int, str]:
    return mode & 0o111, resources.digest(path)


def _version_files(version: Path) -> dict[str, tuple[int, str] | str | None]:
    files: dict[str, tuple[int, str] | str | None] = {}
    for path, mode, link in _tree(version, version):
        relative = path.relative_to(version)
        if relative.parts[0] == _LAUNCHERS:
            continue
        name = relative.as_posix()
        if stat.S_ISREG(mode):
            files[name] = _file_identity(path, mode)
        else:
            files[name] = link
    return files


def _same_entry(left: Path, right: Path) -> bool:
    return _file_identity(left, left.stat().st_mode) == _file_identity(right, right.stat().st_mode)


def _existing_matches(root: Path, installed: Path, seed: Path, incoming: Path) -> bool:
    if not installed.is_dir() or _version_files(installed) != _version_files(incoming):
        return False
    launchers = installed / _LAUNCHERS
    if not _checked(root, launchers) and _pointer(root, "CURRENT", optional=True) == installed.name:
        launchers = root  # B2 stored only the stable root entries.
    _checked(root, launchers)
    _check_launchers(launchers)
    return all(
        _same_entry(layout.executable(launchers, entry), layout.executable(seed, entry))
        for entry in layout.ENTRIES
    )


def _sync_directory(folder: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_synced(source: Path | str, destination: Path | str) -> None:
    with open(source, "rb") as reader, open(destination, "xb") as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())
    shutil.copystat(source, destination)


def _copy_launchers(source: Path, destination: Path) -> None:
    destination.mkdir()
    for name in layout.ENTRIES:
        _copy_synced(layout.executable(source, name), layout.executable(destination, name))
    _check_launchers(destination)


def _stage_location(root: Path) -> tuple[Path, str]:
    """The parent and name prefix of a staging directory."""
    if os.name == "nt":
        # It takes the place of "versions" in every path until the checked build is
        # moved there, so its name is only the eight characters tempfile picks.
        return root, ""
    return root / "versions", ".desktop-stage-"


def abandoned_stages(root: Path) -> list[Path]:
    """Copies that a killed process never finished. The caller holds the installation lock."""
    parent, prefix = _stage_location(root)
    if prefix:
        return list(parent.glob(prefix + "*"))
    return [path for path in parent.iterdir()
            if path.name != "versions" and re.fullmatch(r"[a-z0-9_]{8}", path.name)
            and any(path.glob(f"*/{_LAUNCHERS}"))]


def previous_build(root: Path) -> str | None:
    """The release that CURRENT replaced, if any."""
    return _pointer(root, "PREVIOUS", optional=True)


def stage(root: Path, seed: Path) -> Path:
    """Copy one checked release into the program directory without making it current."""
    incoming = inspect_payload(seed)
    seed = incoming.parents[1]
    try:
        root = _install_root(root)
        destination = root / "versions" / incoming.name
        if _checked(root, destination):
            if not _existing_matches(root, destination, seed, incoming):
                raise PackageError("build_conflict", f"已存在内容不同的同名构建 {incoming.name}。")
            return destination

        managed_paths.make_dir(root, destination.parent)
        parent, prefix = _stage_location(root)
        with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as temporary:
            copied = Path(temporary) / incoming.name  # The checks need the real build ID.
            copied.mkdir()
            _copy_launchers(seed, copied / _LAUNCHERS)
            shutil.copytree(incoming, copied, symlinks=True, copy_function=_copy_synced, dirs_exist_ok=True)
            _check_version(copied)
            for folder, _, _ in os.walk(copied, topdown=False, followlinks=False):
                _sync_directory(Path(folder))
            if _checked(root, destination):
                raise PackageError("build_conflict", f"暂存期间出现了同名构建 {incoming.name}。")
            copied.rename(destination)
            _sync_directory(destination.parent)
            _sync_directory(root)
        return destination
    except OSError as exc:
        raise PackageError("stage_failed", f"无法暂存桌面构建 {incoming.name}。") from exc


def _write_pointer(root: Path, name: str, build_id: str) -> None:
    path = root / name
    _checked(root, path)
    managed_paths.write_bytes(root, path, build_id.encode("ascii") + b"\n")
    _sync_directory(root)


def activate(root: Path, build_id: str, previous: str) -> None:
    """Switch from a known CURRENT, or finish retrying that same switch."""
    try:
        root = _install_root(root)
        _build_id(build_id)
        _build_id(previous)
        current = _pointer(root, "CURRENT")
        if current not in (previous, build_id):
            raise PackageError("version_conflict", f"当前程序指向 {current}，请重新确认要切换的版本。")

        selected = _version_dir(root, build_id)
        _check_version(selected)
        if _checked(root, selected / _LAUNCHERS):
            _check_launchers(selected / _LAUNCHERS)
        if build_id == previous:
            return

        _version_dir(root, previous)
        if previous_build(root) != previous:
            _write_pointer(root, "PREVIOUS", previous)
        if current != build_id:
            _write_pointer(root, "CURRENT", build_id)
    except OSError as exc:
        raise PackageError("activate_failed", f"无法切换到桌面构建 {build_id}。") from exc


def _save_legacy_launchers(root: Path, version: Path) -> Path:
    launchers = version / _LAUNCHERS
    _checked(root, launchers)
    if not launchers.exists():
        _check_launchers(root)
        with tempfile.TemporaryDirectory(prefix=".desktop-launchers-", dir=version) as temporary:
            copied = Path(temporary) / _LAUNCHERS
            _copy_launchers(root, copied)
            _sync_directory(copied)
            _checked(root, launchers)
            copied.rename(launchers)
            _sync_directory(version)
    _check_launchers(launchers)
    return launchers


def _replace_launcher(root: Path, source: Path, entry: Path) -> bool:
    _checked(root, entry)
    if entry.is_file() and _same_entry(source, entry):
        return True
    try:
        managed_paths.write_bytes(root, entry, source.read_bytes(), mode=stat.S_IMODE(source.stat().st_mode))
    except PermissionError as exc:
        if managed_paths.WINDOWS and entry.is_file() and getattr(exc, "winerror", None) in (5, 32, 33):
            return False
        raise
    _sync_directory(root)
    return True


def refresh_launchers(root: Path, build_id: str) -> list[str]:
    """Install the selected launchers and report the Windows entries still in use."""
    try:
        root = _install_root(root)
        selected = _version_dir(root, build_id)
        current = _pointer(root, "CURRENT", optional=True)
        previous = previous_build(root)
        old_build = previous if current == build_id else current
        entries = {name: layout.executable(root, name) for name in layout.ENTRIES}
        for entry in entries.values():
            if _checked(root, entry) and not entry.is_file():
                raise PackageError("invalid_executable", f"固定程序入口不可用 {entry}。")

        if old_build and old_build != build_id:
            # The B2 root entries are the only originals until this copy is published.
            _save_legacy_launchers(root, _version_dir(root, old_build))

        source = selected / _LAUNCHERS
        _checked(root, source)
        if build_id in (current, previous):
            source = _save_legacy_launchers(root, selected)
        else:
            _check_launchers(source)

        pending = []
        for name, entry in entries.items():
            if not _replace_launcher(root, layout.executable(source, name), entry):
                pending.append(name)
        return pending
    except OSError as exc:
        raise PackageError("launcher_failed", f"无法更新桌面构建 {build_id} 的固定程序入口。") from exc


def reinstall(root: Path, seed: Path) -> None:
    """Reinstall after an explicit uninstall without adopting leftover files or third-party commands."""
    from aiteam.desktop import removal

    incoming = inspect_payload(seed)
    for entry in layout.ENTRIES:
        file = layout.executable(root, entry)
        if _checked(root, file) and (not file.is_file() or not _same_entry(file, layout.executable(seed, entry))):
            raise PackageError("command_conflict", f"原来的程序入口仍在使用或已被修改，请先核对 {file}。")
    if current := _pointer(root, "CURRENT", optional=True):
        if current != incoming.name:
            raise PackageError("pending_uninstall", "上次卸载尚未清理程序文件，请先从安装包完成卸载。")
    installed = stage(root, seed)
    removal.capture(root, installed.name, seed=seed)
    if refresh_launchers(root, installed.name):
        raise PackageError("launcher_busy", "桌面命令仍在使用，请关闭相关进程后重试。")
    _write_pointer(root, "CURRENT", installed.name)
