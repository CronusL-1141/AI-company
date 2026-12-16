"""Export a local request sample as importable JSON; check the stored plan amounts by hand."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, get_args

import typer

from aiteam.services.codex_usage_export import CodexUsageExportError, export_codex_usage
from aiteam.types import CodexServiceTier

if TYPE_CHECKING:
    from aiteam.services.codex_charge_check import ChargeCheck

app = typer.Typer(help="导出本地 Codex 逐请求用量样本；手动核对套餐估算存下的金额", no_args_is_help=True)
_DIFFERING_SHOWN = 20

_GAPS = {
    "missing_request_id": "缺少真实 response_id",
    "missing_model": "模型未知",
    "invalid_tokens": "逐请求 token 字段不完整或无效",
    "invalid_timestamp": "账本时间无效",
    "unidentified_token_count": "仅有 token_count、无法确定请求 ID 的事件",
    "unidentified_event_time": "token_count 时间无效",
    "invalid_json": "无法解析的记录",
    "oversized_records": "超过读取上限的记录",
    "symlinks_skipped": "未读取的符号链接",
}


@app.callback()
def account_usage() -> None:
    """只读：导出本地账本，或核对存下的金额；不保存账号或导入批次。"""


@app.command("export")
def export_usage(
    since: str = typer.Option(..., "--since", help="起点（不含），ISO 时间必须含时区"),
    until: str = typer.Option(..., "--until", help="终点（含），ISO 时间必须含时区"),
    service_tier: str = typer.Option(
        ..., "--service-tier", help=f"显式计价假设：{'/'.join(get_args(CodexServiceTier))}",
    ),
    session_root: Path = typer.Option(
        Path("~/.codex/sessions"), "--session-root", help="只读扫描此目录下的 JSONL 会话",
    ),
) -> None:
    """首选 response_id + usage 账本；不导出正文，不从累计值推算请求。"""
    try:
        entries, counts = export_codex_usage(session_root, since, until, service_tier)
    except CodexUsageExportError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo("读取本地会话失败；请检查目录和读取权限。", err=True)
        raise typer.Exit(1) from exc

    typer.echo(
        f"计价档位假设：{service_tier}。仅导出本地所选目录的 (since, until] 样本；"
        "不证明账号绑定、全部客户端覆盖或实际扣款。", err=True,
    )
    typer.echo(
        f"已导出 {len(entries)} 条可验证逐请求账本；"
        f"去重 {counts.get('duplicate_records', 0)} 条；"
        f"忽略 {counts.get('token_count_events_ignored', 0)} 条无请求 ID 的通知事件。", err=True,
    )
    has_gaps = False
    for key, label in _GAPS.items():
        if counts.get(key):
            has_gaps = True
            typer.echo(f"未完整识别：{label} = {counts[key]}。", err=True)
    if not entries:
        typer.echo("没有可导入的请求；不能由此断言区间用量为零。", err=True)
    typer.echo(json.dumps(
        [entry.model_dump(mode="json", exclude_none=True) for entry in entries], ensure_ascii=False, indent=2,
    ))
    if has_gaps:
        raise typer.Exit(2)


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
    from aiteam.database_path import AmbiguousDatabasePathError, default_db_path, resolve_database
    from aiteam.storage.schema_generation import SchemaTooNew, refuse_newer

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
    checks = asyncio.run(_checked(target))
    for check in checks:
        _echo_check(check)
    if not checks:
        typer.echo("没有账号处在有效的额度窗口里，没有可核对的金额。")
    if not all(check.agrees for check in checks):
        raise typer.Exit(2)


async def _checked(database: Path) -> list[ChargeCheck]:
    """The check, run as the node the database belongs to: as in its API, another node's rows are left out."""
    from aiteam.clock import utc_now
    from aiteam.services.codex_charge_check import check_current_windows
    from aiteam.services.usage_backfill import readonly_url
    from aiteam.storage.connection import get_session
    from aiteam.sync import context as sync_context
    from aiteam.sync.node import governance_scope, load_node_status, node_file, registered_node

    url = readonly_url(database)
    async with get_session(url) as session:
        registration = await (await session.connection()).run_sync(registered_node)
    status = await asyncio.to_thread(load_node_status, node_file(database), registration)
    sync_context.set_process_node(status.node_id, status.role.value, own_origins=governance_scope(status).origins)
    return await check_current_windows(url, now=utc_now())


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
