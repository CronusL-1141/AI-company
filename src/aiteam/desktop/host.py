"""Stable non-interactive entry point for the native window and host adapters."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from aiteam.desktop import SERVICE_START_TIMEOUT, install, layout
from aiteam.desktop.layout import PackageError

# Allow for login setup or resume, then a separate wait for the Dashboard.
_WINDOW_TIMEOUT = 900


def _open_window(application: Path, explicit: bool, *, login: bool = False, resume: bool = False,
                 data_dir: Path | None = None) -> dict:
    from aiteam.desktop import maintenance

    first_install = explicit and not layout.user_root().exists()
    root = install.window_installation(application, explicit=explicit, data_dir=data_dir, login=login)
    options = []
    if first_install and login:
        options.append("--first-login")
    elif resume:
        options.append("--resume")
    page = _open_installed(root, options)
    if page.get("reason") == "paused":
        return page  # Nothing would show whether a newer release starts. It waits for the user to resume.
    # The installed release is running by now, so a newer one that cannot start is replaced by it again.
    notice = maintenance.update_from_application(root)
    if notice:
        page = _open_installed(root, [])
        page.setdefault("notice", notice)
    return page


def _open_installed(root: Path, options: list[str]) -> dict:
    """Always enter through the selected launcher. The bundled seed may be newer or older."""
    from aiteam.desktop.recovery import launcher_environment

    command = [str(layout.executable(root, "aiteam-host")), "dashboard", *options]
    try:
        response = subprocess.run(
            command, env=launcher_environment(root), stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            timeout=_WINDOW_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PackageError("startup_timeout", "启动时间过长，服务可能仍在启动，请稍后再打开一次。") from exc
    try:
        data = json.loads(response.stdout)
        if isinstance(data, dict) and data.get("ok") is False and data.get("message"):
            return data
        if response.returncode == 0 and isinstance(data, dict) and data.get("ok") is True and data.get("url"):
            install.note_initialized(root)
            return data
    except ValueError:
        pass
    raise PackageError("launcher_error", "启动器没有返回服务地址，请运行 aiteam-app desktop doctor 检查安装。")


def _headers(url: str) -> dict[str, str]:
    from aiteam.desktop import connection
    from aiteam.mcp.http_headers import connection_headers

    service = connection.connect("mcp", fixed=url)
    if not service.db_path:
        raise PackageError("db_mismatch", "未能核实当前服务的数据库。")
    return connection_headers(service.db_path)


def _dashboard(first_login: bool, resume: bool) -> dict:
    from aiteam import runtime
    from aiteam.desktop import connection, login_state, resident

    root = layout.user_root()
    choice = install.login_on_install(root) if root.is_dir() else None
    if choice is None and first_login:
        choice = True
    initial = {}
    if not resume and choice is not None and not login_state.preference(root):
        initial = resident.initialize(root, login=choice)
    if resume:
        result = runtime.apply("start", timeout=SERVICE_START_TIMEOUT)
        if not result.ok:
            raise PackageError(result.reason, result.message)
    page = connection.dashboard()
    if initial.get("notice"):
        page["notice"] = initial["notice"]
    return page


def _hook(argv: list[str]) -> int:
    """No API imports, service discovery or launcher output on the Hook protocol stream."""
    from aiteam.desktop.hooks import run_hook

    try:
        version = layout.running_version()
        if not version or len(argv) < 2 or argv[0] not in ("cc", "codex"):
            raise PackageError("invalid_hook", "桌面版 Hook 需要已安装的程序、宿主和入口文件。")
        releases = layout.read_object(version / "build.json").get("hook_releases")
        release = releases.get(argv[0]) if isinstance(releases, dict) else None
        if not isinstance(release, str) or not release:
            raise PackageError("invalid_build", "当前构建缺少宿主 Hook 版本，请修复桌面接入。")
        from aiteam.hooks.hook_versions import valid_name

        if not valid_name(release):
            raise PackageError("invalid_build", "当前构建的宿主 Hook 版本无效，请修复桌面接入。")
        os.environ.update(install.bound_environment(version.parents[1]))
        return run_hook(argv[0], Path(argv[1]), argv[2:], release)
    except (OSError, PackageError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _open_session(argv: list[str]) -> int:
    from aiteam.api.session_launch.open_session import run_session

    try:
        version = layout.running_version()
        if not version or len(argv) != 1:
            raise PackageError("invalid_launch", "请在终端里使用本次拉起返回的完整命令。")
        os.environ.update(install.bound_environment(version.parents[1]))
        return run_session(argv[0])
    except (OSError, PackageError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:
        return _hook(argv[1:])
    if argv[:1] == ["open-session"]:
        return _open_session(argv[1:])

    from aiteam.desktop import connection
    from aiteam.runtime import RuntimeConflict

    parser = argparse.ArgumentParser(prog="aiteam-host")
    commands = parser.add_subparsers(dest="action", required=True)
    window = commands.add_parser("desktop-window")
    window.add_argument("--executable", type=Path, required=True)
    window.add_argument("--install", action="store_true")
    window.add_argument("--data-dir", type=Path)
    window.add_argument("--resident", action="store_true")
    window.add_argument("--resume", action="store_true")
    commands.add_parser("resident")
    dashboard = commands.add_parser("dashboard")
    dashboard.add_argument("--first-login", action="store_true")
    dashboard.add_argument("--resume", action="store_true")
    headers = commands.add_parser("http-headers")
    headers.add_argument("--api-url", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "resident":
            from aiteam.desktop import resident

            version = layout.running_version()
            if not version or version.parents[1] != layout.user_root().resolve():
                raise PackageError("not_installed", "请使用已安装的桌面程序管理登录保活。")
            root = version.parents[1]
            os.environ.update(install.bound_environment(root))
            resident.serve(root)
            return 0
        if args.action == "desktop-window":
            if args.data_dir is not None and not args.install:
                raise PackageError("invalid_data_choice", "选择数据目录需要显式安装。")
            data = _open_window(args.executable, args.install, login=args.resident, resume=args.resume,
                                data_dir=args.data_dir)
        else:
            connection.bind_program_data()
            if args.action == "http-headers":
                print(json.dumps(_headers(args.api_url)))
                return 0
            data = _dashboard(args.first_login, args.resume)
    except install.DataChoiceRequiredError as exc:
        data = {"ok": False, **exc.details()}
    except (PackageError, RuntimeConflict) as exc:
        data = {"ok": False, "reason": exc.reason, "message": str(exc)}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        data = {"ok": False, "reason": "launcher_error",
                "message": f"桌面启动失败（{type(exc).__name__}），请检查安装。"}
    if args.action in ("http-headers", "resident"):
        print(data["message"], file=sys.stderr)
        return 1
    if data["ok"]:
        data["message"] = ""
    print(json.dumps(data))
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
