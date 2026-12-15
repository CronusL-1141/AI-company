"""Explicit, current-user system management of the installed desktop API."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from aiteam.desktop import install, layout
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths

from . import _launchd, _systemd, _windows
from ._common import Manager, State, unavailable, uncertain

_RECEIPT = "resident-registration.json"
_MESSAGES = {
    "missing": "当前没有登记登录保活。",
    "running": "登录保活正在运行。",
    "stopped": "登录保活已停止，请查看启动日志。",
}


def _platform() -> str:
    return sys.platform


def _uid() -> int:
    return os.getuid()


@dataclass(frozen=True)
class Registration:
    root: Path
    platform: str
    program: Path
    manager: Manager

    @property
    def receipt(self) -> Path:
        return self.root / _RECEIPT

    def receipt_bytes(self) -> bytes:
        return json.dumps({
            "schema": 1,
            "platform": self.platform,
            "program": str(self.program),
            "registration": self.manager.identity,
        }, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"

    def owned(self) -> bool:
        seen = managed_paths.inspect(self.root, self.receipt, limit=16 * 1024)
        if seen.kind == "absent":
            return False
        if seen.kind == "file" and seen.data == self.receipt_bytes():
            return True
        raise uncertain()

    def record(self) -> None:
        if not self.owned():
            managed_paths.write_bytes(self.root, self.receipt, self.receipt_bytes(), mode=0o600)

    def forget(self) -> None:
        if self.owned():
            managed_paths.unlink(self.root, self.receipt)

    def withdraw(self, state: State) -> None:
        if state.registered:
            self.manager.disable(state)
            if self.manager.inspect(owned=True).registered:
                raise uncertain()
        self.forget()


def _registration(root: Path, platform: str) -> Registration:
    program = layout.executable(root, "aiteam-host")
    if not root.is_absolute() or any(ord(char) < 32 for char in str(program)):
        raise PackageError("invalid_layout", "登录保活需要可识别的桌面程序绝对路径。")
    if platform == "darwin":
        manager = _launchd.LaunchAgent(Path.home(), program, _uid())
    elif platform == "linux":
        manager = _systemd.UserService(Path.home(), program)
    elif platform == "win32":
        manager = _windows.LoginTask(program)
    else:
        raise unavailable()
    return Registration(root, platform, program, manager)


def inspect(root: Path) -> dict:
    """Query status without modifying the installation, registration, or API service."""
    platform = _platform()
    try:
        registration = _registration(root, platform)
        state = registration.manager.inspect(registration.owned())
    except PackageError as exc:
        return {"available": exc.reason in {"registration_foreign", "registration_changed"},
                "registered": False, "running": False, "reason": exc.reason,
                "message": str(exc), "platform": platform}
    reason = "missing"
    if state.registered:
        reason = "running" if state.running else "stopped"
    return {"available": True, "registered": state.registered, "running": state.running,
            "reason": reason, "message": _MESSAGES[reason], "platform": platform}


def enable(root: Path) -> None:
    """Register and start the stable resident entry, or restart an existing stopped job."""
    try:
        registration = _registration(root, _platform())
        install.bound_environment(root)
        if not registration.program.is_file() or not os.access(registration.program, os.X_OK):
            raise PackageError("missing_launcher", "找不到可用的桌面启动器，请先修复安装。")
        before = registration.manager.inspect(registration.owned())
        registration.record()
        try:
            registration.manager.enable(before)
            after = registration.manager.inspect(owned=True)
            if not (after.registered and after.loaded and after.enabled):
                raise uncertain()
        except (OSError, PackageError) as exc:
            if not before.registered:
                try:
                    if isinstance(exc, PackageError) and exc.reason == "registration_foreign":
                        registration.forget()
                    else:
                        registration.withdraw(registration.manager.inspect(owned=True))
                except (OSError, PackageError):
                    # Keep the receipt when we cannot determine how far the system operation got.
                    pass
            raise
    except OSError as exc:
        raise uncertain() from exc


def disable(root: Path) -> None:
    """Withdraw only this installation's verified registration."""
    try:
        registration = _registration(root, _platform())
        before = registration.manager.inspect(registration.owned())
        registration.withdraw(before)
    except OSError as exc:
        raise uncertain() from exc
