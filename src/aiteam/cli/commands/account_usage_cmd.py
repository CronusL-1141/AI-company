"""Check the stored Codex plan amounts by hand."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from aiteam.services.codex_charge_check import ChargeCheck

app = typer.Typer(help="手动核对套餐估算存下的金额", no_args_is_help=True)
_DIFFERING_SHOWN = 20


@app.callback()
def account_usage() -> None:
    """只读：核对存下的金额，不改数据库。"""


@app.command("check")
def check_amounts(
    db: Path | None = typer.Option(
        None, "--db",
        help="数据库路径；默认与 API 相同（AITEAM_DB_PATH，或 OS 数据目录里的 aiteam.db，aiteam paths 可查）",
    ),
) -> None:
    """把各账号当前额度窗口的请求整段重算一遍，和存下的金额比对。

    页面只汇总入库时存下的金额，从不重算；怀疑数字不对时手动跑这个。时段、价格表与计价规则
    都和页面一致：每次请求按发生时在用的价格表。只读打开数据库，不改任何金额。

    退出码：0 全部一致；1 拒绝执行；2 有出入，或有请求还没计价。
    """
    from aiteam.clock import utc_now
    from aiteam.database_path import AmbiguousDatabasePathError, default_db_path, resolve_database
    from aiteam.services.codex_charge_check import check_current_windows
    from aiteam.services.usage_backfill import readonly_url
    from aiteam.storage.schema_generation import SchemaTooNew, refuse_newer
    from aiteam.sync.node import run_as_stored_node

    target = (db or default_db_path()).expanduser()
    if not target.is_file():
        typer.echo(f"拒绝执行：数据库不存在：{target}", err=True)
        raise typer.Exit(1)
    try:
        target = resolve_database(target)
        refuse_newer(target)
    except (SchemaTooNew, AmbiguousDatabasePathError) as exc:
        typer.echo(f"拒绝执行：{exc}", err=True)
        raise typer.Exit(1) from exc
    run_as_stored_node(target)
    checks = asyncio.run(check_current_windows(readonly_url(target), now=utc_now()))
    for check in checks:
        _echo_check(check)
    if not checks:
        typer.echo("没有账号处在有效的额度窗口里，没有可核对的金额。")
    if not all(check.agrees for check in checks):
        raise typer.Exit(2)


def _echo_check(check: ChargeCheck) -> None:
    window = check.interval
    typer.echo(f"账号 {window.account_key[:8]}，{window.window_duration_ms / 3_600_000:g} 小时窗口，"
               f"{window.since.astimezone():%m-%d %H:%M} 到 {window.until.astimezone():%m-%d %H:%M}（本机时间）")
    typer.echo(f"  请求 {check.requests} 次；存下 ${check.stored_usd:,.4f}，重算 ${check.recomputed_usd:,.4f}，"
               f"相差 ${check.stored_usd - check.recomputed_usd:,.4f}")
    if check.pending:
        typer.echo(f"  还没计价 {check.pending} 次：记录器下一轮会补上")
    if check.not_entered:
        typer.echo(f"  有记录、没有入账 {check.not_entered} 次")
    for response_id, stored, again in check.differing[:_DIFFERING_SHOWN]:
        typer.echo(f"  不一致 {response_id}：存下 {_amount(stored)}，重算 {_amount(again)}")
    if len(check.differing) > _DIFFERING_SHOWN:
        typer.echo(f"  …… 共 {len(check.differing)} 次不一致")


def _amount(value: Decimal | None) -> str:
    return "没有价格" if value is None else f"${value:,.6f}"
