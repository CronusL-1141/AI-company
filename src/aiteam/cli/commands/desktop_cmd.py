"""Command-line access to the installed application and its local Dashboard."""

from __future__ import annotations

import json
import subprocess
import webbrowser
from pathlib import Path
from typing import Annotated

import typer

from aiteam.desktop import connection, install, layout
from aiteam.runtime import RuntimeConflict

app = typer.Typer(no_args_is_help=True)
_Json = Annotated[bool, typer.Option("--json", help="以 JSON 输出诊断结果")]
_OBSERVED = {True: "有历史观测", False: "未见匹配记录", None: "观测未知"}
_CONFIGURED = {True: "已配置", False: "未配置", None: "配置无法读取"}


@app.command("open", help="打开或聚焦已安装的桌面窗口")
def open_window() -> None:
    try:
        shell = install.shell_path(layout.user_root())
        subprocess.Popen([str(shell)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except (OSError, layout.PackageError) as exc:
        typer.echo(f"无法打开应用。{exc} 请从安装包打开 AI Team OS。", err=True)
        raise typer.Exit(1) from None


@app.command("browser", help="确保本机服务可用并在系统浏览器中打开任务墙")
def browser() -> None:
    try:
        connection.bind_program_data()
        page = connection.dashboard()
        if not webbrowser.open(page["url"]):
            typer.echo(f"未能打开系统浏览器，请访问 {page['url']}。", err=True)
            raise typer.Exit(1)
        typer.echo(page["url"])
        if page.get("notice"):
            typer.echo(page["notice"], err=True)
    except (RuntimeConflict, layout.PackageError, OSError, webbrowser.Error) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None


def _render(data: dict) -> None:
    program, service = data["program"], data["service"]
    for name, value in (
        ("安装目录", program["root"]), ("安装构建", program["build_id"] or "未安装"),
        ("系统命令", program["cli"] or "未找到"), ("安装包命令", program["alias"]),
        ("数据目录", data["data_dir"]), ("数据库", service["db_path"]),
        ("本机服务", service["message"]), ("服务地址", service["url"]), ("端口", service["port"]),
        ("运行构建", service["build_id"]), ("安装包前端", "可用" if program["dashboard"] else "未就绪"),
    ):
        if value:
            typer.echo(f"{name}  {value}")
    if service["build_id"] and program["build_id"] and program["build_id"] != service["build_id"]:
        typer.echo("当前服务与已安装的程序构建不同，连接仍沿用原服务。")
    for host, label in (("cc", "Claude Code"), ("codex", "Codex")):
        state = data["hosts"][host]
        typer.echo(f"{label}  {_CONFIGURED[state['configured']]}，{_OBSERVED[state['observed']]}  {state['root']}")
    if data["problems"]:
        typer.echo("需要检查的项目  " + "、".join(data["problems"]))


def _show(as_json: bool, *, check: bool) -> None:
    from aiteam.desktop.status import report

    data = report()
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False))
    else:
        _render(data)
    if check and data["problems"]:
        raise typer.Exit(1)


@app.command(help="查看安装版本、服务构建、数据位置及宿主接入情况")
def status(as_json: _Json = False) -> None:
    _show(as_json, check=False)


@app.command(help="只读检查程序、资源与连接，不会启动服务或修复配置")
def doctor(as_json: _Json = False) -> None:
    _show(as_json, check=True)


_DryRun = Annotated[bool, typer.Option("--dry-run", help="只读预览，不修改程序、服务和接入")]


def _maintain(action: str, as_json: bool, dry_run: bool, **kwargs) -> None:
    from aiteam.desktop import maintenance

    try:
        if action == "setup":
            result = maintenance.setup(dry_run=dry_run, **kwargs)
        elif action == "uninstall" and kwargs.pop("installer", False):
            result = maintenance.uninstall_from_installer(dry_run=dry_run)
        else:
            result = maintenance.run(action, dry_run=dry_run, **kwargs)
    except install.DataChoiceRequiredError as exc:
        result = {"ok": False, "action": action, **exc.details()}
    except (layout.PackageError, RuntimeConflict, OSError, ValueError) as exc:
        result = {"ok": False, "action": action, "reason": getattr(exc, "reason", "maintenance_error"),
                  "message": str(exc)}
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
    else:
        typer.echo(result["message"], err=not result["ok"])
        if action == "setup" and result.get("reason") == "data_conflict":
            typer.echo("请用 --data-dir 指定以下数据目录之一：")
            for candidate in result["candidates"]:
                typer.echo(f"  {candidate['data_dir']}  {candidate['size_bytes']} 字节  {candidate['modified_at']}")
        elif action == "setup" and result.get("data_dir"):
            typer.echo(f"数据目录  {result['data_dir']}")
            typer.echo(f"数据库  {result['database']}")
        for profile in result.get("profiles", []):
            typer.echo(f"{profile['host']}  {profile['root']}")
            for change in profile.get("changes", []):
                typer.echo(f"  {change}")
            for path in profile.get("kept", []):
                typer.echo(f"  保留 {path}")
    if not result["ok"]:
        raise typer.Exit(1)


@app.command(help="从当前安装包显式准备用户程序与原有数据位置")
def setup(application: Annotated[Path | None, typer.Option("--application", help="桌面窗口程序的绝对路径")] = None,
          login: Annotated[bool, typer.Option("--resident/--no-resident", help="首次安装时启用登录保活")] = True,
          data_dir: Annotated[Path | None, typer.Option("--data-dir", help="首装选用的已有数据目录绝对路径")] = None,
          dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _maintain("setup", as_json, dry_run, application=application, login=login, data_dir=data_dir)


@app.command(help="切换服务与已接入宿主使用的启动来源")
def switch(to: Annotated[str, typer.Option("--to", help="package 或 source")],
           root: Annotated[Path | None, typer.Option("--root", help="原源码检出目录")] = None,
           python: Annotated[Path | None, typer.Option("--python", help="源码安装所用系统 Python 的绝对路径")] = None,
           dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _maintain("switch", as_json, dry_run, provider=to, checkout=root, python=python)


@app.command(help="按回执完成中断的操作或修复已接入的配置")
def repair(dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _maintain("repair", as_json, dry_run)


@app.command(help="使用已下载的本机安装包更新，保留上一版与原数据")
def update(payload: Annotated[Path | None, typer.Option("--payload", help="安装包内的 payload 目录")] = None,
           finish: Annotated[bool, typer.Option("--finish", help="完成此前已准备的更新")] = False,
           dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _maintain("update", as_json, dry_run, payload=payload, finish=finish)


@app.command(help="原库仍兼容时回到上一次选择的程序和接入")
def rollback(dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _maintain("rollback", as_json, dry_run)


@app.command(help="移除本用户的桌面接入和程序，保留数据与源码")
def uninstall(dry_run: _DryRun = False, as_json: _Json = False,
              installer: Annotated[bool, typer.Option("--installer", hidden=True)] = False) -> None:
    _maintain("uninstall", as_json, dry_run, installer=installer)
