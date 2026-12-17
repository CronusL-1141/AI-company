"""Inspect, connect or disconnect exactly one selected host profile."""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Annotated, get_args

import typer

from aiteam.desktop import settings
from aiteam.desktop.layout import PackageError
from aiteam.types import AdapterAction, AdapterHost, AdapterResult

app = typer.Typer(no_args_is_help=True)
Host = StrEnum("Host", {name.upper(): name for name in get_args(AdapterHost)})
_Host = Annotated[Host, typer.Option("--host", help="要操作的宿主")]
_Root = Annotated[Path, typer.Option("--root", help="该宿主的一个配置根目录")]
_Json = Annotated[bool, typer.Option("--json", help="以 JSON 输出")]
_DryRun = Annotated[bool, typer.Option("--dry-run", help="只读预览，不会写入配置")]


def _show(result: AdapterResult, as_json: bool, *, dry_run: bool = False) -> None:
    if as_json:
        typer.echo(result.model_dump_json())
        return
    typer.echo(f"{result.host}  {result.root}")
    typer.echo(f"来源  {result.provider}   MCP  {result.transport}")
    if result.message:
        typer.echo(result.message, err=not result.ok)
    for item in result.changes:
        typer.echo(item)
    for item in result.kept:
        typer.echo(f"保留 {item}" if result.host == "cc" else item)
    if result.needs_reload and not (dry_run and result.host == "cc"):
        typer.echo("请在宿主中重新载入并核对接入状态。")


def _operation(host: Host, root: Path, action: AdapterAction, as_json: bool, dry_run: bool = False,
               hooks_only: bool = False) -> None:
    try:
        if not root.is_absolute():
            raise PackageError("invalid_profile", "请指定配置根目录的绝对路径。")
        result = settings.operate(host.value, root, action, dry_run=dry_run, hooks_only=hooks_only)
    except (PackageError, OSError) as exc:
        result = AdapterResult(host=host.value, root=root, ok=False, reason=getattr(exc, "reason", "profile_io"),
                               message=str(exc))
    _show(result, as_json, dry_run=dry_run)
    if not result.ok:
        raise typer.Exit(1)


@app.command(help="查看当前和已接入的配置根，或用 --host 和 --root 指定一个配置根")
def status(host: Host | None = None, root: Path | None = None, as_json: _Json = False) -> None:
    if host and root:
        _operation(host, root, "status", as_json)
        return
    if host or root:
        raise typer.BadParameter("请同时指定 --host 和 --root。")
    overview = settings.snapshot()
    if as_json:
        typer.echo(json.dumps(overview, ensure_ascii=False))
    elif not overview["installed"]:
        typer.echo(overview["message"] or "尚未安装桌面版。")
    else:
        for row in overview["hosts"]:
            _show(AdapterResult.model_validate(row), False)


@app.command(help="接入一个配置根，保留其他宿主和账号")
def connect(host: _Host, root: _Root, dry_run: _DryRun = False, as_json: _Json = False,
            hooks_only: bool = typer.Option(False, "--hooks-only", help="保留已有 MCP 传输，只接入 Hook")) -> None:
    _operation(host, root, "connect", as_json, dry_run, hooks_only)


@app.command(help="按接入回执断开一个配置根，保留用户修改")
def disconnect(host: _Host, root: _Root, dry_run: _DryRun = False, as_json: _Json = False,
               no_restore_source: bool = typer.Option(False, "--no-restore-source",
                                                       help="原源码或解释器缺失时断开，不恢复源码注册")) -> None:
    _operation(host, root, "detach" if no_restore_source else "disconnect", as_json, dry_run)


@app.command(help="忘记已消失或被替换的接入目录，只移除桌面登记，不修改宿主文件")
def forget(host: _Host, root: _Root, dry_run: _DryRun = False, as_json: _Json = False) -> None:
    _operation(host, root, "forget", as_json, dry_run)
