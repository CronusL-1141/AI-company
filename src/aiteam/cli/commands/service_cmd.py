"""本机 API 服务的状态与启停命令。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

import typer

if TYPE_CHECKING:
    from aiteam.types import RuntimeStatus

app = typer.Typer(no_args_is_help=True)

_JsonOutput = Annotated[bool, typer.Option("--json", help="以 JSON 输出服务状态与操作结果")]
_Force = Annotated[bool, typer.Option("--force", help="允许在会话工作中或忙闲未确认时继续")]
_DryRun = Annotated[bool, typer.Option("--dry-run", help="检查操作条件，跳过启停")]
_SourceRoot = Annotated[str, typer.Option("--source-root", help="明确指定替换服务使用的 AI Team OS 源码目录")]
_MANAGER_LABELS = {
    "on_demand": "按需启动",
    "foreground": "前台运行",
    "center": "中心节点托管",
    "resident": "登录保活",
    "external": "外部服务",
}


def _with_client_contract(result: RuntimeStatus) -> RuntimeStatus:
    from aiteam import __version__
    from aiteam.paths import API_CONTRACT

    compatible = None
    if result.detail.get("contract"):
        compatible = result.reason != "contract_mismatch"
    detail = dict(result.detail, client_version=__version__, client_contract=API_CONTRACT,
                  contract_compatible=compatible)
    return result.model_copy(update={"detail": detail})


def _contract_rows(result: RuntimeStatus) -> tuple[tuple[str, str], ...]:
    detail = result.detail
    rows = [("本会话安装", f'{detail["client_version"]}（接口第 {detail["client_contract"]} 代）')]
    if contract := detail.get("contract"):
        rows.append(("服务接口", f'第 {contract["current"]} 代（最低接受第 {contract["oldest_client"]} 代客户端）'))
    if result.version:
        verdict = {True: "接口兼容", False: "接口不兼容", None: "未核实服务的接口兼容性"}
        rows.append(("兼容性", verdict[detail["contract_compatible"]]))
    return tuple(rows)


def _run(command: Literal["status", "start", "stop", "restart"], as_json: bool, *,
         force: bool = False, dry_run: bool = False, source_root: str = "") -> None:
    from aiteam import runtime

    if command == "status":
        result = _with_client_contract(runtime.inspect())
    else:
        result = runtime.apply(command, force=force, dry_run=dry_run, source_root=source_root)
    if as_json:
        typer.echo(result.model_dump_json())
    else:
        from aiteam.api.contract import source_description

        message = result.message or ("本机服务正在运行。" if result.state == "running" else "")
        if message:
            typer.echo(message, err=not result.ok)
        for label, value in (
            ("服务地址", result.url),
            ("端口", result.port),
            ("进程号", result.pid),
            ("数据库", result.db_path),
            ("运行版本", result.version),
            ("运行构建", result.build_id),
            ("启动来源", source_description(result.provider) if result.version or result.provider else ""),
            ("解释器", result.provider.python if result.provider else ""),
            ("管理方式", _MANAGER_LABELS.get(result.manager, result.manager)),
            *(_contract_rows(result) if command == "status" else ()),
        ):
            if value not in (None, ""):
                typer.echo(f"{label}  {value}", err=not result.ok)
        if result.ok and result.paused:
            typer.echo("运行 aiteam service start 恢复本机服务。")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command(help="查看本机 API 服务状态（只读）")
def status(as_json: _JsonOutput = False) -> None:
    _run("status", as_json)


@app.command(help="启动本机 API 服务，或恢复已暂停的服务")
def start(as_json: _JsonOutput = False) -> None:
    _run("start", as_json)


@app.command(help="停止本机 API 服务，暂停至主动启动")
def stop(as_json: _JsonOutput = False, force: _Force = False, dry_run: _DryRun = False) -> None:
    _run("stop", as_json, force=force, dry_run=dry_run)


@app.command(help="在原地址重启本机 API 服务")
def restart(as_json: _JsonOutput = False, force: _Force = False, dry_run: _DryRun = False,
            source_root: _SourceRoot = "") -> None:
    _run("restart", as_json, force=force, dry_run=dry_run, source_root=source_root)


resident = typer.Typer(no_args_is_help=True, help="管理当前用户登录后的 API 保活")
app.add_typer(resident, name="resident")


def _resident(command: str, as_json: bool) -> None:
    import json

    from aiteam.desktop import layout
    from aiteam.desktop.login_state import status
    from aiteam.desktop.resident import set_enabled
    from aiteam.runtime import RuntimeConflict

    root = layout.user_root()
    try:
        if not root.is_dir():
            raise layout.PackageError("not_installed", "请先安装桌面程序。")
        result = status(root) if command == "status" else set_enabled(root, command == "on")
        ok = True
    except (OSError, RuntimeConflict, layout.PackageError) as exc:
        result = {"reason": getattr(exc, "reason", "registration_unknown"), "message": str(exc)}
        ok = False
    if as_json:
        typer.echo(json.dumps({"ok": ok, **result}, ensure_ascii=False))
    else:
        typer.echo(result["message"], err=not ok)
    if not ok:
        raise typer.Exit(1)


@resident.command("status", help="查看保活偏好、系统登记和实际就绪状态")
def resident_status(as_json: _JsonOutput = False) -> None:
    _resident("status", as_json)


@resident.command("on", help="登录后保持本机服务运行，保留已有的主动暂停")
def resident_on(as_json: _JsonOutput = False) -> None:
    _resident("on", as_json)


@resident.command("off", help="撤销本应用的登录保活，改为按需启动")
def resident_off(as_json: _JsonOutput = False) -> None:
    _resident("off", as_json)
