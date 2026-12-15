"""Report the saved login choice, system registration and actual API separately."""

from pathlib import Path

from aiteam import runtime
from aiteam.desktop import install, resident_manager, selection
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider, registry
from aiteam.types import DesktopLogin

PAUSED = "本机服务已暂停。运行 aiteam service start 后，登录保活也会恢复。"


def preference(root: Path) -> DesktopLogin | None:
    record = state.read(root, state.LOGIN, DesktopLogin)
    if record:
        if not registry.local_address(record.url)[1]:
            raise PackageError("invalid_record", "登录保活尚未登记固定端口。")
        if not registry.same_database(record.database, install.database_path(root)):
            raise PackageError("db_mismatch", "登录保活和安装记录的数据库不同，未进行操作。")
    return record


def unavailable(reason: str, message: str) -> dict:
    return {"enabled": False, "paused": False, "available": False, "registered": False,
            "running": False, "reason": reason, "message": message}


def status(root: Path) -> dict:
    record = preference(root)
    db = install.database_path(root)
    saved = registry.load(db)
    enabled = bool(record and record.enabled)
    paused = bool(saved and saved.paused)
    result = {"enabled": enabled, "paused": paused, "available": True, "registered": False, "running": False,
              "reason": "off", "message": "登录保活已关闭，可按需启动。"}
    if saved and saved.manager in ("center", "foreground", "external"):
        return {**result, "reason": "managed", "available": False, "message": "当前服务由其他入口管理。"}
    if saved and saved.provider and not selection.owns(root, saved.provider):
        return {**result, "enabled": False, "reason": "different_provider", "available": False,
                "message": "本机服务由其他安装提供。切换到桌面版后可以开启登录保活。"}
    if not enabled and (limit := provider.desktop_limit(db)):
        return unavailable(limit.reason, str(limit))
    if not enabled:
        # A previous failed installation must not permanently disable the setting.
        if record and record.reason in ("manager_unavailable", "manager_command_failed"):
            try:
                manager_status(root)
            except PackageError as exc:
                result.update(reason=exc.reason, message=str(exc), available=False)
        return result
    if paused:
        return {**result, "reason": "paused", "message": PAUSED}
    info = resident_manager.inspect(root)
    live = runtime.inspect(db_path=db, url=record.url)
    ready = bool(info["registered"] and info["running"] and live.ok and live.state == "running"
                 and live.manager == "resident" and saved and saved.manager == "resident"
                 and provider.same(live.provider, saved.provider))
    if info["registered"] or info["reason"] == "missing":
        info["reason"] = "running" if ready else "stopped"
        info["message"] = "登录保活正在运行。" if ready else "登录保活已停止，请查看启动日志。"
    return {**result, **info, "running": ready, "available": info["available"] and
            info["reason"] not in ("registration_changed", "registration_foreign")}


def manager_status(root: Path) -> dict:
    info = resident_manager.inspect(root)
    if not info["available"] or info["reason"] not in ("missing", "stopped", "running"):
        raise PackageError(info["reason"], info["message"])
    return info
