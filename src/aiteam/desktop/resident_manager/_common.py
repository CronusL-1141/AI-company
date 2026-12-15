"""Shared ownership checks and bounded system-manager commands."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths

UNAVAILABLE = "当前系统没有可用的用户服务管理器，仍可按需启动。"
CONFLICTS = {
    "registration_foreign": "系统中已有同名的登录保活登记，请先核对该登记。",
    "registration_changed": "登录保活登记已被修改，请先核对系统中的设置。",
    "registration_unknown": "无法确认登录保活登记，请检查当前用户的服务管理器后重试。",
}


@dataclass(frozen=True)
class State:
    registered: bool = False
    loaded: bool = False
    running: bool = False
    enabled: bool = False
    evidence: str = ""


class Manager(Protocol):
    identity: str

    def inspect(self, owned: bool) -> State: ...
    def enable(self, state: State) -> None: ...
    def disable(self, state: State) -> None: ...


@dataclass(frozen=True)
class Config:
    root: Path
    path: Path
    content: bytes

    def exists(self, owned: bool) -> bool:
        state = managed_paths.inspect(self.root, self.path, limit=64 * 1024)
        if state.kind == "absent":
            return False
        if state.kind == "file" and owned and state.data == self.content:
            return True
        if state.kind == "unknown":
            raise uncertain()
        raise conflict(owned)

    def create(self) -> None:
        self.exists(owned=False)
        managed_paths.write_bytes(self.root, self.path, self.content, mode=0o600)

    def remove(self) -> None:
        if self.exists(owned=True):
            managed_paths.unlink(self.root, self.path)


def conflict(owned: bool) -> PackageError:
    reason = "registration_changed" if owned else "registration_foreign"
    return PackageError(reason, CONFLICTS[reason])


def uncertain() -> PackageError:
    return PackageError("registration_unknown", CONFLICTS["registration_unknown"])


def unavailable() -> PackageError:
    return PackageError("manager_unavailable", UNAVAILABLE)


def run(argv: list[str], *, change: bool = False, windows: bool = False) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if not windows:
        env.update(LC_ALL="C", SYSTEMD_COLORS="0")
    try:
        return subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            check=False, env=env, timeout=12 if change else 4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if windows else 0,
        )
    except FileNotFoundError as exc:
        raise unavailable() from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise uncertain() from exc


def command(argv: list[str]) -> None:
    if run(argv, change=True).returncode:
        raise PackageError("manager_command_failed", "系统服务管理器未能完成操作，请检查登录保活状态后重试。")
