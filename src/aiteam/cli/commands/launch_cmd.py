"""Open a visible assistant session through the local API."""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn, get_args
from urllib.error import HTTPError, URLError
from urllib.request import Request

import typer

from aiteam import paths
from aiteam.api_port import read_api_port
from aiteam.types import LaunchHost, LaunchWhere

# Typer's minimum supported version accepts enums as choices.
_LaunchHost = StrEnum("_LaunchHost", {value: value for value in get_args(LaunchHost)})
_LaunchWhere = StrEnum("_LaunchWhere", {value: value for value in get_args(LaunchWhere)})

_REQUEST_TIMEOUT_SECONDS = 30
_STATUS_LABELS = {
    "opened": "已开窗",
    "manual": "等待手动启动",
    "arrived": "会话已报到",
    "failed": "开窗失败",
    "unknown": "开窗结果未知",
    "preparing": "正在开窗",
}


def _fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _http_error(error: HTTPError) -> str:
    with error:
        try:
            body = json.load(error)
        except (OSError, ValueError):
            body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        reason = detail.get("reason")
        message = detail.get("message") or f"请求失败（HTTP {error.code}）"
        return f"{message}（{reason}）" if reason else message
    return f"请求失败（HTTP {error.code}）"


def _post_launch(payload: dict[str, Any]) -> Any:
    base_url = os.environ.get("AITEAM_API_URL") or paths.api_url_for(
        read_api_port() or paths.DEFAULT_API_PORT
    )
    try:
        request = Request(
            f"{base_url.rstrip('/')}/api/session-launches",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with paths.open_api(request, _REQUEST_TIMEOUT_SECONDS) as response:
            return json.load(response)
    except HTTPError as error:
        _fail(_http_error(error))
    except (URLError, OSError, ValueError) as error:
        _fail(f"未收到拉起回执，请查看拉起记录确认窗口状态。{error}")


def launch(
    host: Annotated[_LaunchHost, typer.Argument(help="目标宿主")],
    prompt: Annotated[str, typer.Option("--prompt", help="新会话的第一句话")],
    cwd: Annotated[Path | None, typer.Option("--cwd", help="已登记项目内的工作目录，默认当前目录")] = None,
    where: Annotated[_LaunchWhere, typer.Option("--where", help="开窗方式")] = _LaunchWhere("auto"),
    account_dir: Annotated[str, typer.Option("--account-dir", help="目标宿主的账号配置目录")] = "",
    model: Annotated[str, typer.Option("--model", help="模型名或别名")] = "",
    task_id: Annotated[str, typer.Option("--task-id", help="关联任务 ID")] = "",
    focus: Annotated[bool, typer.Option("--focus/--no-focus", help="是否请求将新窗口切到前台")] = True,
) -> None:
    """在本机拉起一个新的 Codex 或 Claude Code 交互会话。"""
    try:
        directory = cwd.expanduser().absolute() if cwd is not None else Path.cwd()
        account = str(Path(account_dir).expanduser().absolute()) if account_dir else ""
    except (OSError, RuntimeError) as error:
        _fail(f"路径无法解析。{error}")
    result = _post_launch({
        "host": host,
        "cwd": str(directory),
        "prompt": prompt,
        "where": where,
        "account_dir": account,
        "model": model,
        "task_id": task_id,
        "focus": focus,
    })
    data = result.get("data") if isinstance(result, dict) and result.get("success") else None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        _fail("拉起回执无法识别，请查看拉起记录确认窗口状态。")
    status = data.get("status")
    label = _STATUS_LABELS.get(status) if isinstance(status, str) else None
    if label is None:
        _fail("拉起回执状态无法识别，请查看拉起记录确认窗口状态。")
    typer.echo(f"{label} · {data['id']}")
    for field in ("notice", "manual_command"):
        if data.get(field):
            typer.echo(data[field])
    if status in {"failed", "unknown"}:
        if data.get("reason"):
            typer.echo(data["reason"], err=True)
        raise typer.Exit(1)
