"""``aiteam agents compose``: build a project's agent definitions from its slot fills.

The project writes ``.claude/agent-slots/<name>.md``; this command composes each
with the installed template source into ``.claude/agents/<name>.md``. It writes
only when run, only files it generated itself, and refuses (exit 1) instead of
guessing. ``--check`` compares without writing, for a project's own pre-commit
checks.

The template sources are the ones the running package ships, the same tree the
template list and /os-doctor read (``agent_template_registry.shipped``), unless
``--templates`` names them.
"""

from __future__ import annotations

from pathlib import Path

import typer

from aiteam.services.agent_compose import ComposeError, drift, plan_project, write_project_plan
from aiteam.services.agent_template_registry import shipped

app = typer.Typer(help="Agent 模板：按项目的槽位填充合成项目级 agent", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Agent 模板的项目扩展。"""


@app.command("compose")
def compose(
    check: bool = typer.Option(False, "--check", help="只比对不写；有差异返回 1"),
    project: Path = typer.Option(Path("."), "--project", help="项目根目录（默认当前目录）"),
    templates: Path | None = typer.Option(None, "--templates",  # noqa: UP007
                                          help="模板源目录（默认在已装的插件目录或源码树里找）"),
    write_renames: bool = typer.Option(False, "--write-renames",
                                       help="填充文件里用了已改名的槽位时，顺带把标题改成新名"),
    codex: bool = typer.Option(False, "--codex", help="同时合成 .codex/agents/*.toml（项目有 .codex/ 目录时自动）"),
) -> None:
    """合成 .claude/agent-slots/*.md 为 .claude/agents/*.md（与 .codex/agents/*.toml）。"""
    root = project.resolve()
    if templates is None:
        tree = shipped()
        templates = tree.templates
        if not templates.is_dir():
            typer.echo(f"[ERROR] 找不到模板源。{tree.problem}", err=True)
            raise typer.Exit(code=1)
        if tree.problem:  # the sources are there; the lookup's sentence still goes out (design §10.4 A)
            typer.echo(f"[WARN] {tree.problem}", err=True)
    try:
        plan = plan_project(root, templates, apply_renames=write_renames and not check, codex=codex or None)
    except ComposeError as exc:
        for problem in exc.problems:
            typer.echo(f"[ERROR] {problem}", err=True)
        raise typer.Exit(code=1) from None
    if check:
        differences = drift(plan)
        for line in differences:
            typer.echo(f"[DRIFT] {line}")
        if differences:
            typer.echo("运行 aiteam agents compose 重新合成", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"[OK] {len(plan.outputs)} 份项目合成版与合成结果一致")
        return
    actions = write_project_plan(plan)
    for line in actions:
        typer.echo(f"[OK] {line}")
    if not actions:
        typer.echo(f"[OK] {len(plan.outputs)} 份项目合成版已是最新")
