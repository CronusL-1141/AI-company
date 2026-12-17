"""Record release ownership and retire only the matching per-user program files.

The installation transaction serializes capture and removal. The caller stops
services and withdraws registrations before asking this module to remove files.
An update also retires the releases that nothing points to any more.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from aiteam import paths
from aiteam.desktop import layout, removal_processes, versions
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths

logger = logging.getLogger(__name__)

_RECEIPT = "program-ownership.json"
_INSTALLATION = "installation.json"
_MARKERS = ("CURRENT", "PREVIOUS")
_VERSION_CONTENTS = {"python", "materials", "dashboard", "build.json", "resources.json"}
_VERSION_FILES = {"build.json", "resources.json"}
_LAUNCHERS = ".launchers"
_RECEIPT_LIMIT = 64 * 1024 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATABASE = re.compile(r"\.(db|sqlite|sqlite3)(-(wal|shm|journal))?$", re.IGNORECASE)
_DEVICE = re.compile(r"(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)", re.IGNORECASE)

Proof = tuple[int | None, str]


@dataclass(frozen=True)
class _Build:
    files: dict[str, Proof]
    entries: dict[str, Proof]


@dataclass
class _Plan:
    files: dict[Path, os.stat_result] = field(default_factory=dict)
    folders: dict[Path, os.stat_result] = field(default_factory=dict)
    kept: set[Path] = field(default_factory=set)
    pending: set[Path] = field(default_factory=set)
    fixed_files: set[Path] = field(default_factory=set)
    versions: Path | None = None


def _program_root(root: Path) -> Path:
    if not root.is_absolute() or root.name in {"", ".", ".."}:
        raise PackageError("invalid_program", "无法确认用户级桌面程序目录。")
    return root.parent.resolve() / root.name


def _entry_names() -> tuple[str, ...]:
    return tuple(layout.executable(Path(), entry).name for entry in layout.ENTRIES)


def _release_name(name: str) -> bool:
    relative = PurePosixPath(name)
    parts = relative.parts
    if not parts or relative.as_posix() != name or parts[0] not in _VERSION_CONTENTS:
        return False
    if (len(parts) == 1) != (parts[0] in _VERSION_FILES):
        return False
    return all(
        part not in {".", ".."} and not part.endswith((".", " ")) and not _DEVICE.match(part)
        and all(char not in '\\:<>|?*"' and ord(char) >= 32 for char in part)
        for part in parts
    )


def _ownership_error(path: Path) -> PackageError:
    return PackageError("invalid_ownership", f"无法确认程序文件所有权，请核对 {path.name}。")


def _read_record(root: Path, name: str, limit: int) -> dict | None:
    path = root / name
    try:
        info = managed_paths.metadata(root.parent, path)
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _ownership_error(path)
        seen = managed_paths.inspect(root.parent, path, limit=limit)
        if seen.kind != "file":
            raise _ownership_error(path)
        result = json.loads(seen.data)
    except (OSError, ValueError) as exc:
        raise _ownership_error(path) from exc
    if not isinstance(result, dict):
        raise _ownership_error(path)
    return result


def _parse_files(document: object, *, entries: bool) -> dict[str, Proof]:
    if not isinstance(document, dict) or not document:
        raise ValueError("missing release file inventory")
    if entries and set(document) != set(_entry_names()):
        raise ValueError("unexpected fixed launchers")
    if not entries and not _VERSION_FILES.issubset(document):
        raise ValueError("missing build metadata")
    result = {}
    for name, value in document.items():
        if not entries and not _release_name(name):
            raise ValueError("unexpected release path")
        if (not isinstance(value, list) or len(value) != 2
                or type(value[0]) is not int or not 0 <= value[0] <= 0o7777
                or not isinstance(value[1], str) or not _SHA256.fullmatch(value[1])):
            raise ValueError("invalid file digest")
        result[name] = (value[0], value[1])
    return result


def _read_builds(root: Path, info: os.stat_result) -> dict[str, _Build]:
    document = _read_record(root, _RECEIPT, _RECEIPT_LIMIT)
    if document is None:
        return {}
    builds = document.get("builds")
    if (type(document.get("schema")) is not int or document["schema"] != 1
            or document.get("root") != [info.st_dev, info.st_ino] or not isinstance(builds, dict) or not builds):
        raise _ownership_error(root / _RECEIPT)
    result = {}
    try:
        for build_id, record in builds.items():
            if not layout.valid_build_id(build_id) or not isinstance(record, dict):
                raise ValueError("invalid build")
            result[build_id] = _Build(
                _parse_files(record.get("files"), entries=False),
                _parse_files(record.get("entries"), entries=True),
            )
    except ValueError as exc:
        raise _ownership_error(root / _RECEIPT) from exc
    return result


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _matches_open_file(path_info: os.stat_result, opened: os.stat_result) -> bool:
    if os.name != "nt":
        return _identity(path_info) == _identity(opened)
    # Windows adds execute bits from the path extension. Compare creation times
    # via birthtime on 3.12+ and via ctime on older Python versions.
    path_creation = getattr(path_info, "st_birthtime_ns", path_info.st_ctime_ns)
    opened_creation = getattr(opened, "st_birthtime_ns", opened.st_ctime_ns)
    return (path_info.st_ino != 0 and os.path.samestat(path_info, opened)
            and (path_info.st_mode & ~0o111) == (opened.st_mode & ~0o111)
            and path_info.st_nlink == opened.st_nlink and path_info.st_size == opened.st_size
            and path_info.st_mtime_ns == opened.st_mtime_ns
            and path_creation == opened_creation)


def _digest(anchor: Path, path: Path, before: os.stat_result) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _matches_open_file(before, opened):
            raise OSError(f"File changed before hashing: {path.name}")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = managed_paths.metadata(anchor, path)
        if (after is None or _identity(before) != _identity(after)
                or _identity(opened) != _identity(os.fstat(stream.fileno()))):
            raise OSError(f"File changed during hashing: {path.name}")
    return digest


def _release_files(version: Path, folder: Path) -> Iterator[tuple[str, Proof]]:
    for path in folder.iterdir():
        relative = path.relative_to(version).as_posix()
        if path.parent == version and path.name not in _VERSION_CONTENTS:
            continue
        member = managed_paths.member_metadata(version, path)
        if member is None:
            raise OSError(f"Release entry disappeared: {relative}")
        info, link = member
        if link is not None:  # The native packages normalize runtime links into plain files.
            continue
        if stat.S_ISDIR(info.st_mode):
            yield from _release_files(version, path)
        elif stat.S_ISREG(info.st_mode) and _release_name(relative):
            yield relative, (stat.S_IMODE(info.st_mode), _digest(version, path, info))
        else:
            raise PackageError("invalid_resource", f"无法识别卸载清单中的发行文件 {relative}。")


def _seed_build(root: Path, build_id: str, seed: Path) -> _Build:
    seed = seed.resolve(strict=True)
    if (seed.is_relative_to(root) or root.is_relative_to(seed)
            or any(folder.samefile(root) for folder in (seed, *seed.parents))):
        raise PackageError("independent_release_required", "请使用独立于用户程序目录的发行载荷记录文件。")
    version = versions.inspect_payload(seed)
    if version.name != build_id:
        raise PackageError("build_conflict", f"发行载荷与构建 {build_id} 不匹配。")
    entries = {}
    for name in _entry_names():
        entry = seed / name
        info = managed_paths.metadata(seed, entry)
        if info is None or not stat.S_ISREG(info.st_mode):
            raise PackageError("invalid_executable", f"发行载荷缺少固定命令 {name}。")
        entries[name] = (stat.S_IMODE(info.st_mode), _digest(seed, entry, info))
    return _Build(dict(_release_files(version, version)), entries)


def capture(root: Path, build_id: str, *, seed: Path | None = None) -> None:
    """Record the clean seed's files before making the installed build available.

    The seed is the explicit installer's already trusted payload. Existing user
    files are never used to infer that they belong to the release.
    """
    try:
        root = _program_root(root)
        if not layout.valid_build_id(build_id):
            raise PackageError("invalid_build", "无法识别桌面版的构建号。")
        info = managed_paths.metadata(root.parent, root)
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise PackageError("missing_program", "程序安装目录不可用，无法记录卸载清单。")
        builds = _read_builds(root, info)
        if seed is None:
            if build_id in builds:
                return
            raise PackageError("independent_release_required", "没有该构建的文件回执。请提供独立的发行载荷。")
        incoming = _seed_build(root, build_id, seed)
        if build_id in builds:
            if builds[build_id] == incoming:
                return
            raise PackageError("build_conflict", f"同名构建 {build_id} 与已有文件回执不一致。")
        builds[build_id] = incoming
        _write_builds(root, info, builds)
    except PackageError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PackageError("ownership_failed", "无法记录桌面程序文件所有权。") from exc


def _write_builds(root: Path, info: os.stat_result, builds: dict[str, _Build]) -> None:
    document = {
        "schema": 1,
        "root": [info.st_dev, info.st_ino],
        "builds": {key: {"files": build.files, "entries": build.entries} for key, build in builds.items()},
    }
    payload = (json.dumps(document, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
    if len(payload) > _RECEIPT_LIMIT:
        raise _ownership_error(root / _RECEIPT)
    managed_paths.write_bytes(root.parent, root / _RECEIPT, payload, mode=0o600)
    if os.name != "nt":
        handle = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _version_candidates(version: Path, build: _Build) -> dict[Path, set[Proof]]:
    return {
        **{version / name: {proof} for name, proof in build.files.items()},
        **{version / _LAUNCHERS / name: {proof} for name, proof in build.entries.items()},
    }


def _candidates(root: Path, builds: dict[str, _Build]) -> dict[Path, set[Proof]]:
    result: dict[Path, set[Proof]] = {}
    for build_id, build in builds.items():
        result.update(_version_candidates(root / "versions" / build_id, build))
        for name, proof in build.entries.items():
            result.setdefault(root / name, set()).add(proof)

    # Older Windows first installs wrote CURRENT in text mode, producing CRLF.
    for name in _MARKERS:
        endings = (b"\n", b"\r\n") if os.name == "nt" and name == "CURRENT" else (b"\n",)
        result[root / name] = {
            (None, hashlib.sha256(build_id.encode("ascii") + ending).hexdigest())
            for build_id in builds for ending in endings
        }
    return result


@dataclass(frozen=True)
class _UserData:
    folders: frozenset[Path]
    databases: frozenset[Path]

    def protects(self, target: Path) -> bool:
        return target in self.databases or any(target.is_relative_to(folder) for folder in self.folders)


def _location_names(values: Iterable[str]) -> Iterator[Path]:
    for value in filter(None, values):
        path = Path(os.path.abspath(Path(value).expanduser()))
        yield path
        try:
            yield path.resolve()
        except (OSError, RuntimeError):
            continue


def _user_data(root: Path) -> _UserData:
    """Use both the bound paths and current overrides, without opening the database."""
    record = _read_record(root, _INSTALLATION, 16 * 1024)
    if record is not None and not (
        record.get("schema") == 1
        and all(isinstance(record.get(key), str) and Path(record[key]).is_absolute()
                for key in ("data_dir", "database"))
    ):
        raise _ownership_error(root / _INSTALLATION)
    record = record or {}
    folders = frozenset(_location_names((record.get("data_dir", ""), os.getenv(paths.DATA_DIR_ENV, ""))))
    database = _location_names((record.get("database", ""), os.getenv("AITEAM_DB_PATH", "")))
    family = frozenset(
        path.with_name(path.name + suffix) for path in database
        for suffix in ("", "-wal", "-shm", "-journal") if path.name
    )
    return _UserData(folders, family)


def _file_candidate(
    plan: _Plan, root: Path, target: Path, proofs: set[Proof], data: _UserData,
) -> None:
    try:
        info = managed_paths.metadata(root.parent, target)
        if info is None:
            return
        if target.parent == root and stat.S_ISREG(info.st_mode):
            plan.fixed_files.add(target)
        if (data.protects(target) or _DATABASE.search(target.name) or info.st_nlink != 1
                or not stat.S_ISREG(info.st_mode)):
            plan.kept.add(target)
            return
        digest = _digest(root.parent, target, info)
        if any(digest == expected and (mode is None or stat.S_IMODE(info.st_mode) == mode)
               for mode, expected in proofs):
            plan.files[target] = info
        else:
            plan.kept.add(target)
    except managed_paths.LinkedPathError as exc:
        plan.kept.add(exc.link)
    except NotADirectoryError:
        plan.kept.add(target)
    except OSError:
        plan.pending.add(target)


def _folder_candidate(plan: _Plan, root: Path, target: Path, data: _UserData) -> None:
    try:
        info = managed_paths.metadata(root.parent, target)
        if info is None:
            return
        if target == root / "versions" and stat.S_ISDIR(info.st_mode):
            plan.versions = target
        if data.protects(target) or not stat.S_ISDIR(info.st_mode):
            plan.kept.add(target)
        else:
            plan.folders[target] = info
    except managed_paths.LinkedPathError as exc:
        plan.kept.add(exc.link)
    except NotADirectoryError:
        plan.kept.add(target)
    except OSError:
        plan.pending.add(target)


def _plan(root: Path, candidates: dict[Path, set[Proof]], data: _UserData) -> _Plan:
    plan = _Plan()
    folders: set[Path] = set()
    for target, proofs in candidates.items():
        _file_candidate(plan, root, target, proofs, data)
        # Siblings share the same ancestors. Only deduplicate names, never file metadata.
        for parent in target.parents:
            if parent == root or parent in folders:
                break
            folders.add(parent)

    for folder in sorted(folders, key=lambda item: (-len(item.parts), item)):
        _folder_candidate(plan, root, folder, data)
    return plan


def _delete(root: Path, plan: _Plan) -> int:
    removed = 0
    # Keep the fixed commands and markers reachable while removing version files.
    ordered = sorted(plan.files, key=lambda path: (path.parent == root, path.name in _MARKERS, path.name == "CURRENT"))
    for target in ordered:
        original = plan.files[target]
        try:
            current = managed_paths.metadata(root.parent, target)
            if current is None:
                continue
            if _identity(current) != _identity(original):
                plan.kept.add(target)
                continue
            managed_paths.unlink(root.parent, target)
            removed += 1
        except FileNotFoundError:
            continue
        except managed_paths.LinkedPathError as exc:
            plan.kept.add(exc.link)
        except OSError:
            plan.pending.add(target)
            return removed

    for folder, original in plan.folders.items():
        try:
            current = managed_paths.metadata(root.parent, folder)
            if current is None:
                continue
            # Removing children changes the directory's timestamps.
            if not os.path.samestat(current, original) or current.st_mode != original.st_mode:
                plan.kept.add(folder)
            elif not managed_paths.remove_empty_dir(root.parent, folder):
                plan.kept.add(folder)
        except managed_paths.LinkedPathError as exc:
            plan.kept.add(exc.link)
        except OSError:
            plan.kept.add(folder)
    return removed


def _result(root: Path, plan: _Plan, message: str, *, removed: int = 0, would_remove: int = 0) -> dict:
    return {
        "removed": removed,
        "would_remove": would_remove,
        "pending": sorted(path.relative_to(root).as_posix() for path in plan.pending),
        "kept": sorted(path.relative_to(root).as_posix() for path in plan.kept),
        "message": message,
    }


def remove(root: Path, *, dry_run: bool = False) -> dict:
    """Remove owned, unchanged program files. The original receipt makes retry safe."""
    plan = _Plan()
    retry = "请退出占用程序后，从平台安装介质再次执行卸载。"
    try:
        root = _program_root(root)
        info = managed_paths.metadata(root.parent, root)
        if info is None:
            return _result(root, plan, "没有待清理的桌面程序目录。")
        if not stat.S_ISDIR(info.st_mode):
            raise _ownership_error(root)
        builds = _read_builds(root, info)
        if not builds:
            plan.kept.add(root)
            return _result(root, plan, "没有程序文件所有权回执，已保留程序目录。")
        data = _user_data(root)
        # Our own interpreter already prevents deletion. The independent installer
        # must check the files afresh. A preview still needs the full inventory.
        if not dry_run and Path(sys.executable).is_relative_to(root / "versions"):
            plan.pending.add(root)
            return _result(root, plan, "仍有进程使用桌面程序。" + retry)
        plan = _plan(root, _candidates(root, builds), data)
    except (OSError, PackageError) as exc:
        plan.kept.add(root)
        return _result(root, plan, f"无法确认可清理的程序文件，已保留程序目录。{exc}")

    preview = len(plan.files) if dry_run else 0
    if plan.pending:
        return _result(root, plan, f"无法读取部分桌面程序文件。{retry}", would_remove=preview)
    if plan.files or plan.folders:
        busy = removal_processes.program_in_use(plan.versions, tuple(sorted(plan.fixed_files)))
        if busy is not False:
            plan.pending.add(root)
            reason = "仍有进程使用桌面程序。" if busy else "无法核实桌面程序是否仍被占用。"
            return _result(root, plan, reason + retry, would_remove=preview)
    blocked = removal_processes.first_windows_delete_blocker(plan.files)
    if blocked is not None:
        plan.pending.add(blocked)
        return _result(root, plan, "部分程序文件无法移除。" + retry, would_remove=preview)
    if dry_run:
        return _result(root, plan, f"可移除 {len(plan.files)} 个桌面程序文件。", would_remove=len(plan.files))
    removed = _delete(root, plan)
    message = f"已移除 {removed} 个桌面程序文件。"
    if plan.pending:
        message += retry
    return _result(root, plan, message, removed=removed)


def _retire(root: Path, build_id: str, build: _Build, data: _UserData) -> bool:
    """Whether the release is gone. An open session can still run it: it then waits for a later update."""
    version = root / "versions" / build_id
    if not version.exists():
        return True  # An earlier pass ended before it could update the receipt.
    if removal_processes.program_in_use(version, ()) is not False:
        return False
    plan = _plan(root, _version_candidates(version, build), data)
    if plan.pending or removal_processes.first_windows_delete_blocker(plan.files) is not None:
        return False
    _delete(root, plan)
    return not version.exists()


def prune(root: Path, kept: set[str]) -> None:
    """Delete the releases outside *kept* and the copies an interrupted update left behind.

    The caller holds the installation lock. The change that asked for this is already
    complete, so a failure is logged and the next update tries again.
    """
    try:
        root = _program_root(root)
        for folder in versions.abandoned_stages(root):
            shutil.rmtree(folder)
        info = managed_paths.metadata(root.parent, root)
        builds = _read_builds(root, info)
        data = _user_data(root)
        remaining = {build_id: build for build_id, build in builds.items()
                     if build_id in kept or not _retire(root, build_id, build, data)}
        if remaining and remaining != builds:
            _write_builds(root, info, remaining)
        elif builds and not remaining:  # The kept releases predate this receipt.
            managed_paths.unlink(root.parent, root / _RECEIPT)
    except (OSError, PackageError) as exc:
        logger.warning("Earlier desktop releases were not removed: %s", exc)
