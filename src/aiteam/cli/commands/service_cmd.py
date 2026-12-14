"""本机 API 服务的状态与启停命令。"""

from typing import Annotated, Literal

import typer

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


def _run(command: Literal["status", "start", "stop", "restart"], as_json: bool, *,
         force: bool = False, dry_run: bool = False, source_root: str = "") -> None:
    from aiteam import runtime

    if command == "status":
        result = runtime.inspect()
    else:
        result = runtime.apply(command, force=force, dry_run=dry_run, source_root=source_root)
    if as_json:
        typer.echo(result.model_dump_json())
    else:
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
            ("启动来源", result.provider.code_root if result.provider else ""),
            ("解释器", result.provider.python if result.provider else ""),
            ("管理方式", _MANAGER_LABELS.get(result.manager, result.manager)),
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
