"""``aiteam usage``: the time-bucketed usage ledger's backfill (preview by default).

The logic lives in :mod:`aiteam.services.usage_backfill`; this module parses options
and prints. The service is imported inside the command so ``aiteam --help`` stays light.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

app = typer.Typer(help="分时用量账本：从磁盘上还在的会话原件与 Codex 账本回填（默认只预览）", no_args_is_help=True)

EXIT_OK = 0
EXIT_REFUSED = 1

_HARNESS_LABEL = {"claude-code": "Claude Code", "codex": "Codex"}
_SOURCE_LABEL = {
    "found": "有用量、可回填",
    "no_usage": "原件里没有计费调用",
    "transcript_gone": "登记的原件已不在磁盘",
    "no_transcript": "没有登记原件、也找不到",
    "in_flight": "还在跑（实时采集在写，本次跳过）",
    "shared_transcript": "与另一行共用同一份原件（只算一次）",
    "not_the_session_row": "同一会话的其他 Leader 行（只算最早一行）",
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
    if report.unbucketed_requests:
        typer.echo(f"\nClaude Code 没有时间戳、进不了任何桶的请求：{report.unbucketed_requests}")
    if report.rows_behind_file:
        typer.echo("agents 行的四层累计与原件当前内容不一致的来源（行测得早于文件最后一次增长，"
                   f"下次测量会改写）：{report.rows_behind_file}")
    if report.codex_skipped or report.codex_unreadable:
        skipped = "，".join(f"{key} {count}" for key, count in sorted(report.codex_skipped.items()))
        typer.echo(f"Codex 不计入的响应记录：{skipped or '无'}；读不了的记录 {report.codex_unreadable}")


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

    - Claude Code：agents 行登记的（或按 cc id、会话 id 找得到的）会话原件，逐请求按 15 分钟分桶。
    - Codex：本机 Codex 账本的全部桶窗口按账本重算。

    默认只预览：只读打开数据库，按宿主、按本机日期列出能回填的桶数与来源覆盖。

    --apply：与实时采集走同一个「比对后写」入口，事实没变的桶不动；重跑结果不变；
    与实时采集重叠的来源不会重复计；不删除、不清零任何已有的桶。宿主会按保留期清理
    旧会话原件，越早执行，能回填的日子越多。

    aiteam 不在 PATH 上时，用运行 OS 的解释器：python3 -m aiteam usage backfill

    退出码：0 完成；1 拒绝执行，数据库未被改动。
    """
    from aiteam.database_path import AmbiguousDatabasePathError, default_db_path, resolve_database
    from aiteam.services.usage_backfill import BackfillRefusedError, run_backfill
    from aiteam.storage.schema_generation import SchemaTooNew, refuse_newer

    target = (db or default_db_path()).expanduser()
    if not target.is_file():
        typer.echo(f"拒绝执行：数据库不存在：{target}", err=True)
        raise typer.Exit(EXIT_REFUSED)
    try:
        target = resolve_database(target)
        refuse_newer(target)
        report = asyncio.run(run_backfill(target, apply=apply, progress=lambda line: typer.echo(line, err=True)))
    except (BackfillRefusedError, SchemaTooNew, AmbiguousDatabasePathError) as exc:
        typer.echo(f"拒绝执行：{exc}", err=True)
        raise typer.Exit(EXIT_REFUSED) from exc
    _echo_report(report, days=None if days == 0 else days)
    if not apply:
        typer.echo("\n预览：没有写入任何数据。加 --apply 写入。")
