"""Run the local API on a validated, already reserved TCP listener."""

from __future__ import annotations

import argparse
import os

from aiteam.runtime import process, provider, registry
from aiteam.runtime.foreground import adopt_listener, bind_listener, check_address, serve_listener

_MANAGERS = {"foreground", "on_demand", "center", "resident"}


def _verify_managed(host: str, port: int, manager: str) -> None:
    db = registry.selected_db()
    registry.check_migration(db)
    status = registry.load(db)
    if not status or status.manager != manager or status.paused or not status.url:
        raise registry.RuntimeConflict("managed", f"数据库 {db} 尚未启用 {manager} 托管启动。")
    if registry.local_address(status.url) != (host, port):
        raise registry.RuntimeConflict("address_conflict", f"数据库 {db} 的托管地址为 {status.url}。")
    source = status.provider
    if source is None or not provider.same(source, provider.current()) or source.launcher != provider.LAUNCHER:
        raise registry.RuntimeConflict("source_unavailable", f"数据库 {db} 的托管启动来源与当前安装不符。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--fd", type=int)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    manager = os.environ.get("AITEAM_RUNTIME_MANAGER", "foreground")
    if manager not in _MANAGERS:
        parser.error("AITEAM_RUNTIME_MANAGER 必须是 foreground、on_demand、center 或 resident。")
    if os.environ.get("AITEAM_API_URL"):
        parser.error("AITEAM_API_URL 指定的地址仅供连接。")
    try:
        host = check_address(args.host, args.port, manager)
        if manager in {"center", "resident"}:
            # The supervisor can hold the startup lock during a verified handoff.
            _verify_managed(host, args.port, manager)
        if args.fd is not None:
            with adopt_listener(args.fd, host, args.port) as listener:
                serve_listener(listener, reload=args.reload, detached=manager == "on_demand")
        elif manager == "foreground":
            _launch_foreground(host, args.port, args.reload)
        else:
            with bind_listener(host, args.port) as listener:
                serve_listener(listener, reload=args.reload, detached=manager == "on_demand")
    except (registry.RuntimeConflict, OSError, ValueError) as exc:
        parser.error(f"无法监听 {args.host}:{args.port}（{exc}）")
    except ModuleNotFoundError as exc:
        if exc.name != "uvicorn":
            raise
        parser.error("uvicorn 未安装，请使用服务所属的 Python 运行 pip install 'uvicorn[standard]'。")


def _launch_foreground(host: str, port: int, reload: bool) -> None:
    with process.prepare_foreground(port, host=host, manager="foreground", db_path=None) as (listener, target, env):
        if not provider.same(target, provider.current()):
            raise SystemExit(process.handoff_foreground(listener, target, env, reload=reload))
        os.environ.clear()
        os.environ.update(env)
        serve_listener(listener, reload=reload)


if __name__ == "__main__":
    main()
