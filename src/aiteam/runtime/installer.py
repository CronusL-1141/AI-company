"""Check the local service from a fresh interpreter after updating a source installation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import aiteam
from aiteam.runtime import center, coordinator, provider, registry
from aiteam.runtime.legacy_entries import find_legacy_entries
from aiteam.types import RuntimeStatus


def _report(status: RuntimeStatus) -> int:
    if status.detail.get("stopped") and status.ok:
        print(f"[OK] 本机服务已由 {status.detail['old_version']} 升级到 {status.version}，"
              f"已核实 {status.url} 上的新进程 {status.pid}、数据库和启动来源。")
        return 0
    if status.reason in {"busy_agents", "busy_status_unverified", "manual_api_url"}:
        print(f"[SKIP] {status.message}")
    elif not status.ok or status.reason:
        print(f"[WARN] {status.message} 请运行 aiteam service status 核对服务。")
        if status.reason == "contract_mismatch" and status.state == "running":
            return 0  # Still running, incompatible with this client. No successful switch claimed.
        return 1
    elif status.paused:
        print("[SKIP] 本机服务已暂停，保留暂停设置。")
    elif status.state != "running":
        print("[SKIP] 本机服务未运行，没有启动它。")
    elif status.manager in ("center", "resident"):
        action = "运行 aiteam service restart" if status.manager == "center" else "在桌面应用中完成更新"
        print(f"[SKIP] 本机服务由 {status.manager} 管理，仍在运行 {status.version}。需要重启时请{action}。")
    elif not provider.same(status.provider, provider.current()) or status.manager != "on_demand":
        print(f"[SKIP] 无法确认本机服务由此安装按需启动，仍在运行 {status.version}，没有重启。")
    else:
        print(f"[OK] 磁盘版本 {aiteam.__version__}，本机服务仍在运行 {status.version}，没有重启。")
    return 0


def main(checkout: Path, folders: list[Path], *, previous: tuple[str, int] | None = None) -> int:
    if Path(provider.current().code_root) != (checkout / "src").resolve():
        print("[WARN] 加载的包与本次更新的源码位置不符，未启停服务。")
        return 1
    try:
        db = registry.selected_db()
        if center.needs_refresh(db):
            print("[WARN] 中心节点仍使用旧启动命令。请在该节点核对并运行 "
                  "python3 scripts/install_center_launchd.py --apply，更新程序未改动 launchd。")
        for entry in find_legacy_entries(config_dirs=folders, source_roots=(checkout,), db_path=db):
            print(f"[WARN] 旧启动入口 {entry.location} 使用 {entry.code_root} 下的 {entry.version}，"
                  f"仍可能重启共享服务。请更新或移除该入口。更新命令为 {entry.update_command}")
        return _report(coordinator.upgrade_running(db, previous=previous))
    except (OSError, registry.RuntimeConflict) as exc:
        print(f"[WARN] 无法核实本机服务（{exc}）。请运行 aiteam service status。")
        return 1


if __name__ == "__main__":
    checkout, evidence, *folders = sys.argv[1:]
    sys.exit(main(Path(checkout), [Path(folder) for folder in folders], previous=json.loads(evidence)))
