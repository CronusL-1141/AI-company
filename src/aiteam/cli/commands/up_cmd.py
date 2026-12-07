"""AI Team OS CLI — up command.

Start the API server (uvicorn). It listens on loopback unless ``--host`` says
otherwise: the API has no accounts, so every interface opens every read and write
to whoever reaches it.
"""

from __future__ import annotations

import os

import typer
from rich.console import Console

from aiteam.local_access import ALLOWED_HOSTS_ENV, configured_hosts, join_hosts
from aiteam.paths import API_HOST, DEFAULT_API_PORT, api_url_for, migration_lock
from aiteam.session_env import scrub_process_env

app = typer.Typer()
console = Console()

# The IPv4 wildcard: every interface, loopback included.
_ALL_INTERFACES = "0.0.0.0"


def _listen_address(value: str) -> str:
    """``--host``: the loopback address, or every IPv4 interface (which includes it).

    Hooks, the MCP servers and os_restart_api reach the API at ``API_HOST`` only; a
    server bound anywhere else (a LAN address, ::1, or :: - asyncio binds the IPv6
    wildcard IPv6-only) would sit where none of them look.
    """
    if value in (API_HOST, _ALL_INTERFACES):
        return value
    raise typer.BadParameter(
        f"只能是 {API_HOST} 或 {_ALL_INTERFACES}（全部网卡，含回环）：本机的 hook、MCP 与 "
        f"os_restart_api 固定经 {API_HOST} 连 API，绑 {value} 它们会连不上")


@app.callback(invoke_without_command=True)
def up(
    api_port: int = typer.Option(DEFAULT_API_PORT, "--api-port", help="API服务器端口"),
    host: str = typer.Option(
        API_HOST, "--host", callback=_listen_address,
        help=f"监听地址：{API_HOST}（默认，只听本机）或 {_ALL_INTERFACES}（全部网卡，含回环；API 无鉴权）"),
    allow_host: list[str] = typer.Option(
        [], "--allow-host", help=f"另外接受的 Host 名（可重复；本机名字总是接受），写入 {ALLOWED_HOSTS_ENV}"),
    no_dashboard: bool = typer.Option(False, "--no-dashboard", help="仅启动API，不启动Dashboard"),
    reload: bool = typer.Option(False, "--reload", help="开发模式，自动重载"),
) -> None:
    """Start the AI Team OS API server."""
    try:
        import uvicorn
    except ImportError:
        console.print("[red]错误: uvicorn未安装，请运行 pip install 'uvicorn[standard]'[/red]")
        raise typer.Exit(1)

    lock = migration_lock()
    if lock is not None:
        console.print(f"[red]OS 数据目录正在迁移（进程 {lock['pid']}，锁 {lock['path']}），"
                      "迁移结束会自行拉起服务；现在不启动。[/red]")
        raise typer.Exit(1)

    allowed = _allow_hosts(allow_host)
    console.print("[bold blue]AI Team OS[/bold blue] API 服务器启动中...")
    if host != API_HOST:
        console.print(f"[bold red]警告: 监听 {host}（全部网卡），API 没有鉴权，能连到本机的人都能读写 OS 数据。"
                      "只在可信网络里这样做，用完改回默认。[/bold red]")
        if not allowed:
            console.print("  别的机器用名字或地址访问时，把那个名字加进 --allow-host，否则答 400。")
    if allowed:
        console.print(f"  另外接受的 Host: [yellow]{allowed}[/yellow]")
    console.print(f"  API地址: [green]{api_url_for(api_port)}[/green]")
    console.print(f"  API文档: [green]{api_url_for(api_port)}/docs[/green]")

    if no_dashboard:
        console.print("  Dashboard: [dim]已禁用[/dim]")
    else:
        console.print("  Dashboard: [yellow]尚未集成（使用 --no-dashboard 跳过）[/yellow]")

    console.print()

    # This process becomes the API (and the parent of any reload worker): drop the
    # launching session's credentials and identity first.
    scrub_process_env()
    uvicorn.run(
        "aiteam.api.app:create_app",
        host=host,
        port=api_port,
        reload=reload,
        factory=True,
    )


def _allow_hosts(extra: list[str]) -> str:
    """Add ``extra`` to the API's allowed Host names, in this process's environment
    (the server and any reload worker read it). Returns the whole list."""
    value = join_hosts(set(configured_hosts()) | set(extra))
    if value:
        os.environ[ALLOWED_HOSTS_ENV] = value
    return value
