"""Handle one requested login setting change outside the API that it may replace."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from aiteam import runtime
from aiteam.desktop import install, layout, login_state, resident, selection
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import control, provider, registry, restart, restart_worker


def request(root: Path, enabled: bool, *, running_build: str) -> dict:
    """Only a locally installed API may request a handoff for its own verified process."""
    db = install.database_path(root)
    saved = registry.load(db)
    if not saved or not selection.owns(root, saved.provider):
        raise PackageError("different_build", "请先切换到本机已安装的桌面程序。")
    if state.pending(root):
        raise PackageError("pending_operation", "程序操作尚未完成，请先运行 desktop repair。")
    status = runtime.inspect(db_path=db)
    if not status.ok or status.state != "running" or status.manager not in ("on_demand", "resident"):
        raise PackageError("managed", "请先确认当前服务的管理方式。")
    if not provider.same(status.provider, saved.provider) or not running_build or status.build_id != running_build:
        raise PackageError("different_build", "实际提供服务的构建已变化，请刷新状态。")
    pid = os.getpid()
    deadline = time.monotonic() + 10
    if not control.target_verified(db, status, expected_pid=pid, expected_created_at=None, deadline=deadline):
        raise PackageError("ownership_unverified", "实际提供服务的进程已经变化，请刷新状态。")
    host, port = registry.local_address(status.url)
    if issue := restart.guard_idle(port, host=host, db_path=db, deadline=deadline):
        raise PackageError(issue["error"], issue["detail"])
    if enabled:
        login_state.manager_status(root)
    restart_worker.start_control_process(db, "resident", ["on" if enabled else "off", str(pid), str(status.created_at)])
    return {"accepted": True, "message": "已请求切换。服务可能短暂断开，请刷新状态核对结果。"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("selection", choices=("on", "off"))
    parser.add_argument("pid", type=int)
    parser.add_argument("birth", type=float)
    args = parser.parse_args(argv)
    try:
        resident.set_enabled(layout.user_root(), args.selection == "on",
                             expected_pid=args.pid, expected_created_at=args.birth)
    except (OSError, runtime.RuntimeConflict, PackageError) as error:
        print(f"切换登录保活未完成。{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
