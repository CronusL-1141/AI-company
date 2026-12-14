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
from aiteam.paths import API_HOST, DEFAULT_API_PORT, api_url_for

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
    api_port: int | None = typer.Option(
        None, "--api-port", min=0, max=65535,
        help=f"API 端口（默认沿用已登记地址，首次用 {DEFAULT_API_PORT}；首次指定 0 由系统分配）",
    ),
    host: str = typer.Option(
        API_HOST, "--host", callback=_listen_address,
        help=f"监听地址：{API_HOST}（默认，只听本机）或 {_ALL_INTERFACES}（全部网卡，含回环；API 无鉴权）"),
    allow_host: list[str] = typer.Option(
        [], "--allow-host", help=f"另外接受的 Host 名（可重复；本机名字总是接受），写入 {ALLOWED_HOSTS_ENV}"),
    no_dashboard: bool = typer.Option(False, "--no-dashboard", help="仅启动API，不启动Dashboard"),
    reload: bool = typer.Option(False, "--reload", help="开发模式，自动重载"),
) -> None:
    """Start the AI Team OS API server."""
    from aiteam.runtime import RuntimeConflict
    from aiteam.runtime.process import run_foreground

    manager = os.environ.get("AITEAM_RUNTIME_MANAGER", "foreground")
    if manager not in {"foreground", "center", "resident"}:
        console.print("AITEAM_RUNTIME_MANAGER 只接受 foreground、center 或 resident。", style="red")
        raise typer.Exit(1)

    allowed = _allow_hosts(allow_host)
    try:
        code = run_foreground(
            api_port, host=host, manager=manager, reload=reload,
            on_start=lambda url: _print_startup(url, host, allowed, no_dashboard),
        )
    except RuntimeConflict as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1) from exc
    except (OSError, ValueError) as exc:
        address = api_url_for(api_port) if api_port is not None else "已登记或默认地址"
        console.print(f"API 无法在 {address} 启动（{exc}）", style="red", markup=False)
        raise typer.Exit(1) from exc
    if code:
        raise typer.Exit(code)


def _print_startup(url: str, host: str, allowed: str, no_dashboard: bool) -> None:
    console.print("[bold blue]AI Team OS[/bold blue] API 服务器启动中...")
    if host != API_HOST:
        console.print(f"[bold red]警告: 监听 {host}（全部网卡），API 没有鉴权，能连到本机的人都能读写 OS 数据。"
                      "只在可信网络里这样做，用完改回默认。[/bold red]")
        if not allowed:
            console.print("  别的机器用名字或地址访问时，把那个名字加进 --allow-host，否则答 400。")
    if allowed:
        console.print(f"  另外接受的 Host: [yellow]{allowed}[/yellow]")
    console.print(f"  API地址: [green]{url}[/green]")
    console.print(f"  API文档: [green]{url}/docs[/green]")

    if no_dashboard:
        console.print("  Dashboard: [dim]已禁用[/dim]")
    else:
        console.print("  Dashboard: [yellow]尚未集成（使用 --no-dashboard 跳过）[/yellow]")

    console.print()

def _allow_hosts(extra: list[str]) -> str:
    """Add ``extra`` to the API's allowed Host names, in this process's environment
    (the server and any reload worker read it). Returns the whole list."""
    value = join_hosts(set(configured_hosts()) | set(extra))
    if value:
        os.environ[ALLOWED_HOSTS_ENV] = value
    return value
