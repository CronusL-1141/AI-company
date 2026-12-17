"""``aiteam usage``: backfill and portable snapshots of the time-bucketed usage ledger.

Register the transfer commands and print the backfill report. Services are
imported inside the commands so ``aiteam --help`` stays light.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from aiteam.cli.commands import usage_transfer_cmd

app = typer.Typer(help="分时用量账本的回填、导出和跨电脑合并", no_args_is_help=True)
app.command("export")(usage_transfer_cmd.export_file)
app.command("import")(usage_transfer_cmd.import_file)
app.command("imports")(usage_transfer_cmd.imports)

EXIT_OK = 0
EXIT_REFUSED = 1

_HARNESS_LABEL = {"claude-code": "Claude Code", "codex": "Codex"}
_SOURCE_LABEL = {
    "found": "有用量、可回填",
    "no_usage": "原件未能定位分时用量",
    "transcript_gone": "找不到原始记录",
    "no_match": "同名文件没有与账本相符的用量格",
    "no_transcript": "未登记路径，找不到原始记录",
    "in_flight": "还在跑（实时采集在写，本次跳过）",
    "shared_transcript": "与另一行共用同一份原件（只算一次）",
    "not_the_session_row": "同一会话的其他 Leader 行（只算最早一行）",
}

_CLAUDE_AMOUNT_REASONS = {
    "transcript_gone": "找不到原始记录",
    "mismatched_usage": "与已有用量格不符",
    "unpriced_usage": "缺少适用价格、请求编号或计价明细，或沿用已有金额",
    "no_usage": "原件未能定位分时用量",
    "no_transcript": "未登记路径，找不到原始记录",
    "unmatched_source": "未匹配到可回填的来源",
    "in_flight": "仍在采集",
    "shared_transcript": "与另一来源共用原件",
    "not_the_session_row": "同会话的其他 Leader 行",
}

_LEFT_OUT = {
    "other_provider": "经其他服务商，没有价格",
    "copy": "分叉会话重放的副本",
}


@app.callback()
def usage() -> None:
    """分时用量账本。"""


def _echo_report(report, *, days: int | None) -> None:
    typer.echo(f"数据库：{report.db}（{'写入' if report.applied else '只读打开，预览'}）")
    if not report.ledger_present:
        typer.echo("注意：库里还没有分时账本的表（API 还没以新版本启动），预览按空账本计算")
    for harness, label in _HARNESS_LABEL.items():
        typer.echo(f"\n== {label} ==")
        for key, count in sorted(report.sources.get(harness, {}).items()):
            typer.echo(f"  来源 {_SOURCE_LABEL.get(key, key)}：{count}")
        earliest = report.earliest_day(harness)
        typer.echo(f"  最早可回填日期（本机时区）：{earliest.isoformat() if earliest else '无'}")
        write = report.writes.get(harness)
        if write is not None:
            verb = "已" if report.applied else "将"
            typer.echo(
                f"  桶：{verb}新增 {write.inserted}，{verb}覆写 {write.updated}，不变 {write.unchanged}，"
                f"库里有而这次没有（保留不动）{write.retained}，{verb}改写项目 {write.relabelled}"
            )
        rows = sorted((day, stat) for (name, day), stat in report.days.items() if name == harness)
        shown = rows if days is None else rows[-days:]
        if shown:
            typer.echo("  日期（本机时区）    桶数   来源数   回复次数")
            for day, stat in shown:
                typer.echo(f"  {day.isoformat()}  {stat.buckets:>8}  {len(stat.sources):>6}  {stat.requests:>9}")
            if len(shown) < len(rows):
                typer.echo(f"  …… 更早的 {len(rows) - len(shown)} 天未列出（--days 0 列全部）")
    _echo_claude_amounts(report)
    _echo_amounts(report)
    if report.unbucketed_requests:
        typer.echo(f"\nClaude Code 没有时间戳、进不了任何桶的请求：{report.unbucketed_requests}")
    if report.rows_behind_file:
        typer.echo("agents 行的四层累计与原件当前内容不一致的来源（行测得早于文件最后一次增长，"
                   f"下次测量会改写）：{report.rows_behind_file}")
    if report.codex_skipped or report.codex_unreadable:
        skipped = "，".join(f"{key} {count}" for key, count in sorted(report.codex_skipped.items()))
        typer.echo(f"Codex 不计入的响应记录：{skipped or '无'}；读不了的记录 {report.codex_unreadable}")


def _echo_claude_amounts(report) -> None:
    typer.echo("\n== Claude Code 的本机金额 ==")
    if report.ledger_present and not report.claude_amounts_present:
        typer.echo("  库里还没有金额汇总的表，预览按尚未入账计算")
    amounts = report.claude_amounts
    verb = "已" if report.applied else "将"
    typer.echo(f"  {verb}补上金额 {amounts.newly_priced} 次，仍无金额 {amounts.remaining_requests} 次")
    for reason, label in _CLAUDE_AMOUNT_REASONS.items():
        count = amounts.unpriced[reason]
        if count:
            typer.echo(f"  {label}：{count} 次")


def _echo_amounts(report) -> None:
    typer.echo("\n== Codex 的金额 ==")
    if report.amounts is None:
        typer.echo("  库里还没有金额汇总的表（API 还没以新版本启动），启动一次后再预览")
        return
    verb, charges = "已" if report.applied else "将", report.amounts.charges
    typer.echo(f"  缺线程的金额行：{verb}补上 {charges.named} 次")
    typer.echo(f"  没有入账的请求：{verb}补成待计价 {charges.entered} 次"
               + (f"，由运行中的服务接着计价，约 {report.amounts.minutes_to_price} 分钟" if charges.entered else ""))
    if charges.left_out:
        reasons = "，".join(f"{_LEFT_OUT[key]} {count}" for key, count in sorted(charges.left_out.items()))
        typer.echo(f"  不入账的请求：{reasons}")
    typer.echo(f"  按会话与 15 分钟求和，与金额行不一致的格：{report.amounts.wrong_sums}"
               + (f"（{verb}按金额行重写）" if report.amounts.wrong_sums else ""))
    unmatched = report.amounts.without_usage
    outlook = "这部分金额没有显示，请反馈给维护者" if report.applied else "写入用量之后应为 0"
    typer.echo(f"  有金额、对不上用量的格：{unmatched}" + (f"（{outlook}）" if unmatched else ""))


@app.command("backfill")
def backfill(
    apply: bool = typer.Option(False, "--apply", help="真正写入（默认只读打开数据库预览，不写任何东西）"),
    db: Path | None = typer.Option(
        None, "--db",
        help="数据库路径；默认与 API 相同（AITEAM_DB_PATH，或 OS 数据目录里的 aiteam.db，aiteam paths 可查）",
    ),
    days: int = typer.Option(14, "--days", min=0, help="每个宿主列出最近多少天（0 = 全部）"),
) -> None:
    """把磁盘上还在的用量原件回填进分时账本。

    - Claude Code：读取能找到的会话原件，逐请求按 15 分钟分桶，为新增或与账本一致的格补上可计算的金额。
      登记路径失效时在本机已知的 Claude 配置目录中找同名文件，只补四层用量和请求数都相同的旧格。
      保留登记路径、已有用量和金额。预览列出能补上金额的请求次数及其余请求没有金额的原因。
      使用请求发生时的本机价目，缺价时取之后首份适用价。用 --db 指定非默认库时，从目标库所在目录
      的 pricing/claude 读本机价目历史。复制数据库时也请复制这份历史，否则只能使用随包价目。
    - Codex：本机 Codex 账本的全部桶窗口按账本重算。
    - Codex 的金额：补上早先版本没记的线程；账本里有、没有入账的请求补成待计价，由运行中的服务
      接着计价；按会话与 15 分钟的汇总和逐次金额核对，不一致的重写。已经算好的金额不改。

    默认只预览：只读打开数据库，按宿主、按本机日期列出能回填的桶数与来源覆盖。

    --apply：与账本比对后写入。重跑结果不变，与实时采集重叠的来源只算一次。
    宿主会按保留期清理旧会话原件，越早执行，能回填的日子越多。

    aiteam 不在 PATH 上时，用运行 OS 的解释器：python3 -m aiteam usage backfill

    退出码：0 完成；1 拒绝执行，数据库未被改动。
    """
    from aiteam.database_path import AmbiguousDatabasePathError, default_db_path, resolve_database
    from aiteam.services.usage_backfill import BackfillRefusedError, run_backfill
    from aiteam.storage.schema_generation import SchemaTooNew, refuse_newer
    from aiteam.sync.node import run_as_stored_node

    target = (db or default_db_path()).expanduser()
    if not target.is_file():
        typer.echo(f"拒绝执行：数据库不存在：{target}", err=True)
        raise typer.Exit(EXIT_REFUSED)
    try:
        target = resolve_database(target)
        refuse_newer(target)
        run_as_stored_node(target)
        report = asyncio.run(run_backfill(target, apply=apply, progress=lambda line: typer.echo(line, err=True)))
    except (BackfillRefusedError, SchemaTooNew, AmbiguousDatabasePathError) as exc:
        typer.echo(f"拒绝执行：{exc}", err=True)
        raise typer.Exit(EXIT_REFUSED) from exc
    _echo_report(report, days=None if days == 0 else days)
    if not apply:
        typer.echo("\n预览：没有写入任何数据。加 --apply 写入。")
