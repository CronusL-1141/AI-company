"""Local desktop settings for interactive use, with no automatic registration on read."""

from __future__ import annotations

import shutil
from pathlib import Path

from aiteam import paths
from aiteam.desktop import adapters, install, layout, login_state, resident_handoff
from aiteam.desktop.layout import PackageError
from aiteam.runtime.registry import RuntimeConflict, same_database
from aiteam.types import AdapterAction, AdapterHost, AdapterResult, AdapterTarget


def _matches_service(root: Path, database: str) -> None:
    if database:
        installed_db = Path(install.bound_environment(root)["AITEAM_DB_PATH"])
        if not same_database(installed_db, Path(database)):
            raise PackageError("db_mismatch", "当前服务连接的数据库不同，请从桌面应用打开对应的任务墙。")


def profile_status(target: AdapterTarget) -> AdapterResult:
    if adapters.pending(target.program_root):
        return AdapterResult(host=target.host, root=target.root, ok=False, reason="pending_operation",
                             message="上次操作中断，请运行 aiteam-app desktop repair。")
    if issue := adapters.unavailable(target):
        if target.root_id or any(t.host == target.host and t.root == target.root
                                 for t in adapters.registered(target.program_root)):
            return issue
    return adapters.execute(target, "status", "preview", "")


def profiles(root: Path) -> list[AdapterTarget]:
    """The caller's two defaults come first. Other known locations are included once."""
    defaults = [adapters.select("cc", paths.own_cc_config_dir()), adapters.select("codex", paths.codex_home())]
    result = {(item.host, item.root): item for item in defaults}
    active = layout.selected_version(root)
    for item in adapters.registered(root):
        key = (item.host, item.root)
        if key in result and item.global_config != result[key].global_config:
            raise PackageError("profile_conflict", "同一配置根指向不同的用户 MCP 文件，请核对 Claude Code 启动方式。")
        result[key] = item.model_copy(update={"version_dir": active})
    return list(result.values())


def snapshot(database: str = "", running_build: str = "") -> dict:
    root = layout.user_root()
    data = {"installed": False, "build_id": "", "running_build": running_build, "hosts": [], "message": "",
            "command": str(layout.executable(root, "aiteam-app")), "cli": shutil.which("aiteam") or ""}
    if not root.exists():
        return data
    try:
        version = layout.selected_version(root)
        data["build_id"] = version.name
        data["target"] = layout.native_target()
        _matches_service(root, database)
        data["resident"] = login_state.status(root)
        data["hosts"] = [profile_status(profile).model_dump(mode="json") for profile in profiles(root)]
        data["installed"] = True
        if not Path(data["command"]).is_file():
            data["message"] = "安装包命令缺失，请先修复桌面程序。"
        elif running_build and version.name != running_build:
            data["message"] = "程序已安装，当前服务仍在运行其他构建。"
    except (PackageError, RuntimeConflict, OSError) as exc:
        data["message"] = str(exc)
    return data


def change_login(enabled: bool, *, database: str, running_build: str) -> dict:
    root = layout.user_root()
    if not database:
        raise PackageError("db_mismatch", "无法确认当前服务使用的数据库，未更改登录保活。")
    _matches_service(root, database)
    return resident_handoff.request(root, enabled, running_build=running_build)


def operate(host: AdapterHost, folder: Path, action: AdapterAction, *, dry_run=False,
            database: str = "", hooks_only: bool = False) -> AdapterResult:
    root = layout.user_root()
    _matches_service(root, database)
    target = adapters.select(host, folder, hooks_only=hooks_only)
    if action == "status":
        return profile_status(target)
    return adapters.change([target], action, dry_run=dry_run)[0]
