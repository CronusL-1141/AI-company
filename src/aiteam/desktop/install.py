"""Explicit first install. Opening an existing installation never initializes a missing database."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

from aiteam import paths
from aiteam.atomic_write import write_text_atomically
from aiteam.clock import from_timestamp
from aiteam.database_path import default_db_path
from aiteam.desktop import layout, resources
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths

_RECEIPT = "installation.json"


def _missing_data() -> PackageError:
    return PackageError("missing_data_dir", "上次的原数据目录或数据库当前不可用。请连接原磁盘，或定位已有目录。")


class DataChoiceRequiredError(PackageError):
    def __init__(self, resolution: paths.DataDirResolution):
        super().__init__("data_conflict", "找到了两份数据。请选择这次要打开的那一份，另一份会保留。")
        self.candidates = [
            {
                "data_dir": candidate.path,
                "database": str(Path(candidate.path) / paths.DB_NAME),
                "size_bytes": candidate.db_size,
                "modified_at": from_timestamp(candidate.db_mtime).astimezone().isoformat(timespec="seconds"),
            }
            for candidate in resolution.evidence
            if candidate.state == "database" and candidate.db_mtime is not None
        ]

    def details(self) -> dict:
        return {"reason": self.reason, "message": str(self), "candidates": self.candidates}


def _absolute_choice(data_dir: Path) -> Path:
    data_dir = data_dir.expanduser()
    if not data_dir.is_absolute():
        raise PackageError("invalid_data_choice", "请指定列出的数据目录的绝对路径。")
    return data_dir.resolve()


def _new_data_location(data_dir: Path | None) -> dict:
    resolution = paths.resolve_data_dir()
    override = os.environ.get("AITEAM_DB_PATH")
    if data_dir is not None:
        directory = _absolute_choice(data_dir)
        if not any(c.state == "database" and c.role in ("canonical", "legacy")
                   and Path(c.path).resolve() == directory for c in resolution.evidence):
            raise PackageError("invalid_data_choice", f"数据目录 {data_dir} 无可用的候选库。请重新核对已有数据。")
        database = (directory / paths.DB_NAME).resolve()
        if not database.is_file():
            raise _missing_data()
        if ((resolution.mode == "env" and resolution.path.resolve() != directory)
                or (override and default_db_path().resolve() != database)):
            raise PackageError("db_mismatch", "当前环境指定了另一处数据，请先核对环境变量与所选目录。")
        return {"data_dir": str(directory), "database": str(database), "initialized": True}

    if resolution.mode == "conflict":
        raise DataChoiceRequiredError(resolution)
    directory = resolution.path.resolve()
    database = (default_db_path() if override else directory / paths.DB_NAME).resolve()
    if ((directory.exists() and not directory.is_dir())
            or (not database.parent.is_dir() and database.parent != directory)
            or (database.exists() and not database.is_file())):
        raise _missing_data()
    initialized = database.is_file()
    has_data_trace = any(c.state not in ("absent", "empty") or c.link_target for c in resolution.evidence)
    would_initialize = not initialized and not override and resolution.mode != "env"
    if has_data_trace and (resolution.mode == "missing" or would_initialize):
        raise _missing_data()
    return {"data_dir": str(directory), "database": str(database), "initialized": initialized}


def _receipt(root: Path) -> dict:
    record = layout.read_object(root / _RECEIPT)
    if (record.get("schema") != 1 or not isinstance(record.get("initialized"), bool)
            or not all(isinstance(record.get(k), str) and Path(record[k]).is_absolute()
                       for k in ("data_dir", "database", "executable"))):
        raise PackageError("invalid_record", "桌面安装记录不完整，请修复安装。")
    return record


def _save(root: Path, record: dict) -> None:
    write_text_atomically(root / _RECEIPT, json.dumps(record, ensure_ascii=False) + "\n", fsync=True)


def database_path(root: Path) -> Path:
    """Read the installation identity without initializing or opening its data."""
    return Path(_receipt(root)["database"])


def bound_environment(root: Path) -> dict[str, str]:
    """The service manager and window need the paths chosen during installation, even after logout."""
    record = _receipt(root)
    database = Path(record["database"])
    if (not Path(record["data_dir"]).is_dir() or not database.parent.is_dir()
            or (record["initialized"] and not database.is_file())):
        raise _missing_data()
    return {paths.DATA_DIR_ENV: record["data_dir"], "AITEAM_DB_PATH": record["database"]}


def _installed_data(root: Path, data_dir: Path | None) -> dict[str, str]:
    environment = bound_environment(root)
    if data_dir is not None and _absolute_choice(data_dir) != Path(environment[paths.DATA_DIR_ENV]):
        raise PackageError("db_mismatch", f"已安装的桌面程序绑定到 {environment[paths.DATA_DIR_ENV]}。")
    return {"data_dir": environment[paths.DATA_DIR_ENV], "database": environment["AITEAM_DB_PATH"]}


def preview_data(data_dir: Path | None = None) -> dict:
    """Check the recorded binding or resolve first-install data without writing to disk."""
    root = layout.user_root()
    if root.exists():
        return _installed_data(root, data_dir)
    return _new_data_location(data_dir)


def note_initialized(root: Path) -> None:
    """Once the service has actually opened the database, later opens must find that file."""
    record = _receipt(root)
    if not record["initialized"] and Path(record["database"]).is_file():
        _save(root, {**record, "initialized": True})


def shell_path(root: Path) -> Path:
    shell = Path(_receipt(root)["executable"])
    if not shell.is_file():
        raise PackageError("missing_shell", "桌面应用位置已变动。请从新的应用位置打开一次。")
    return shell


def application_payload(root: Path) -> Path | None:
    """The last explicitly opened installation medium, if it is still present."""
    value = _receipt(root).get("payload")
    if isinstance(value, str) and value and Path(value).is_absolute() and Path(value).is_dir():
        return Path(value)
    return None


def login_on_install(root: Path) -> bool | None:
    """The choice made before publishing the program, even if the first child was interrupted."""
    value = _receipt(root).get("login_on_install")
    return value if isinstance(value, bool) else None


def _install(seed: Path, root: Path, application: Path, data_dir: Path | None, location: dict,
             login: bool | None) -> None:
    from aiteam.desktop import removal

    version = layout.selected_version(seed)
    layout.check_version(version)
    root.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        if os.name == "nt":
            # Replace the desktop component during staging. An extra directory
            # would put the deepest dependencies beyond the Windows path budget.
            stage = Path(tempfile.mkdtemp(prefix="", dir=root.parent))
            cleanup.callback(shutil.rmtree, stage)
        else:
            temp = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=".desktop-", dir=root.parent))
            stage = Path(temp) / "program"
            stage.mkdir()
        removal.capture(stage, version.name, seed=seed)
        destination = stage / "versions" / version.name
        shutil.copytree(version, destination, symlinks=True)
        layout.check_version(destination)
        try:
            resources.verify_resources(destination)
        except resources.ResourceError as exc:
            raise PackageError("changed_resources", str(exc)) from exc
        for name in layout.ENTRIES:
            shutil.copy2(layout.executable(seed, name), layout.executable(stage, name))
        if _new_data_location(data_dir) != location:
            raise _missing_data()
        if not Path(location["data_dir"]).is_dir():
            paths.create_data_dir_if_absent()
            if _new_data_location(data_dir) != location or not Path(location["data_dir"]).is_dir():
                raise _missing_data()
        _save(stage, {"schema": 1, "executable": str(application), "payload": str(seed),
                      "login_on_install": login, **location})
        managed_paths.write_bytes(stage, stage / "CURRENT", version.name.encode("ascii") + b"\n", mode=0o600)
        # The new directory appears as a unit. Another installer may have finished first.
        try:
            stage.rename(root)
        except OSError:
            if not (root / "CURRENT").is_file():
                raise
        else:
            if os.name == "nt":
                # The scratch name no longer belongs to us after publication.
                cleanup.pop_all()


def window_installation(application: Path, *, explicit: bool = False, data_dir: Path | None = None,
                        login: bool | None = None) -> Path:
    """The read-only application payload locates the per-user program, never an arbitrary checkout."""
    from aiteam.desktop import adapters, versions
    from aiteam.desktop import program_state as state
    from aiteam.types import DesktopSelection

    root = layout.user_root()
    if not application.is_absolute() or not application.is_file():
        raise PackageError("missing_shell", "未找到启动桌面窗口的程序。")
    application = application.resolve()
    if not root.exists():
        location = _new_data_location(data_dir)
        if not explicit:
            raise PackageError("setup_required", "安装并打开 AI Team OS。Claude Code 和 Codex 可稍后在设置中接入。")
        version = layout.running_version()
        if version is None:
            raise PackageError("missing_build", "请从安装包内打开 AI Team OS。")
        _install(version.parents[1], root, application, data_dir, location, login)
    elif state.read(root, state.RETIRED, DesktopSelection):
        _installed_data(root, data_dir)
        version = layout.running_version()
        if not explicit or not version or version.parents[1] == root.resolve():
            raise PackageError("setup_required", "已移除桌面接入。请从安装包选择安装并打开。")
        with adapters.program_lock(root):
            _installed_data(root, data_dir)
            versions.reinstall(root, version.parents[1])
            state.write(root, state.RETIRED, None)
    layout.selected_version(root)
    _installed_data(root, data_dir)
    record = _receipt(root)
    version = layout.running_version()
    if version and version.parents[1] != root.resolve():
        payload = str(version.parents[1])
        if record["executable"] != str(application) or record.get("payload") != payload:
            _save(root, {**record, "executable": str(application), "payload": payload})
    elif record["executable"] != str(application):
        _save(root, {**record, "executable": str(application)})
    return root
