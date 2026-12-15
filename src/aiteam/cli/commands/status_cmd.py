"""AI Team OS CLI — global status command."""

from __future__ import annotations

import logging

import typer
from rich.console import Console
from rich.table import Table

from aiteam.api.exceptions import NotFoundError
from aiteam.cli.display import print_error, print_status, print_warning
from aiteam.cli.manager import get_local_manager, run_async
from aiteam.cli.online import LocalApi, LocalApiError, has_team_path, open_local_api
from aiteam.types import Team

app = typer.Typer(name="status", help="状态概览")
console = Console()
logger = logging.getLogger(__name__)


@app.callback(invoke_without_command=True)
def status(
    team: str | None = typer.Option(None, "--team", "-t", help="指定团队名称（默认显示全局概览）"),
) -> None:
    """View global status overview."""
    try:
        if team and not has_team_path(team):
            print_status(run_async(get_local_manager().get_status(team)))
            return
        with open_local_api() as api:
            if team:
                print_status(api.get_team_status(team))
            else:
                _print_overview(api)
    except Exception as e:
        print_error(f"获取状态失败: {e}")
        raise typer.Exit(code=1) from None


def _print_overview(api: LocalApi) -> None:
    teams = api.list_teams()
    if not teams:
        print_warning("暂无团队。使用 'aiteam team create' 创建团队，或 'aiteam init' 初始化项目。")
        return

    summaries = api.get_dashboard_summary()
    if summaries is None:
        counts = _read_legacy_counts(api, teams)
    else:
        counts = {
            summary.id: (
                summary.agent_count,
                summary.active_task_count,
                summary.completed_task_count,
                summary.total_task_count,
            )
            for summary in summaries
        }

    table = Table(title="全局状态概览")
    table.add_column("团队", style="bold cyan")
    table.add_column("编排模式", style="green")
    table.add_column("Agent数", justify="right")
    table.add_column("活跃任务", justify="right", style="yellow")
    table.add_column("已完成", justify="right", style="green")
    table.add_column("总任务", justify="right")

    for team in teams:
        numbers = counts.get(team.id)
        cells = ("-", "-", "-", "-") if numbers is None else tuple(map(str, numbers))
        table.add_row(team.name, team.mode.value, *cells)
    console.print(table)


def _read_legacy_counts(api: LocalApi, teams: list[Team]) -> dict[str, tuple[int, int, int, int]]:
    counts: dict[str, tuple[int, int, int, int]] = {}
    local_manager = None
    for team in teams:
        try:
            if has_team_path(team.name):
                summary = api.get_team_status(team.name)
            else:
                local_manager = local_manager or get_local_manager()
                summary = run_async(local_manager.get_status(team.name))
        except (LocalApiError, NotFoundError) as exc:
            # Keep the per-team placeholders for an application error, such
            # as a team being deleted between the list and details requests.
            if isinstance(exc, LocalApiError) and exc.code not in {"not_found", "bad_request", "internal_error"}:
                raise
            logger.debug("无法读取团队 %r 的状态: %s", team.name, exc)
            continue
        counts[team.id] = (
            len(summary.agents),
            len(summary.active_tasks),
            summary.completed_tasks,
            summary.total_tasks,
        )
    return counts
