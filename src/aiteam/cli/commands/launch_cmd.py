"""Open a visible assistant session through the local API."""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn, get_args
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

import typer

from aiteam import paths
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
    fallback = f"请求失败（HTTP {error.code}）"
    if not isinstance(body, dict):
        return fallback
    detail = body.get("detail")
    if isinstance(detail, dict):
        reason, message = detail.get("reason"), detail.get("message")
    elif error.code in {421, 426}:
        reason = body.get("reason") or body.get("code") or body.get("error")
        message = detail if isinstance(detail, str) else body.get("message")
    else:
        return fallback
    return f"{message or fallback}（{reason}）" if reason else message or fallback


def _post_launch(payload: dict[str, Any]) -> Any:
    from aiteam import runtime
    from aiteam.runtime import transport

    override = os.environ.get("AITEAM_API_URL", "")
    headers = {"Content-Type": "application/json"}
    try:
        base_url = override
        if not override or paths.is_loopback_host(urlsplit(override).hostname):
            status = runtime.ensure(capability="api")
            if not status.ok or status.state != "running" or not status.url:
                _fail(status.message)
            base_url = status.url
            headers.update(transport.database_headers(status.db_path))
        request = Request(
            f"{base_url.rstrip('/')}/api/session-launches",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with transport.open_api(request, _REQUEST_TIMEOUT_SECONDS) as response:
            return json.load(response)
    except HTTPError as error:
        _fail(_http_error(error))
    except (URLError, OSError, ValueError) as error:
        _fail(f"未收到拉起回执，请查看拉起记录确认窗口状态。{error}")


def _manual(launch_id: str) -> NoReturn:
    from aiteam.api.session_launch.open_session import run_session

    raise typer.Exit(run_session(launch_id, manual=True))


def launch(
    host: Annotated[_LaunchHost | None, typer.Argument(help="目标宿主")] = None,
    prompt: Annotated[str | None, typer.Option("--prompt", help="新会话的第一句话")] = None,
    cwd: Annotated[Path | None, typer.Option("--cwd", help="已登记项目内的工作目录，默认当前目录")] = None,
    where: Annotated[_LaunchWhere, typer.Option("--where", help="开窗方式")] = _LaunchWhere("auto"),
    account_dir: Annotated[str, typer.Option("--account-dir", help="目标宿主的账号配置目录")] = "",
    model: Annotated[str, typer.Option("--model", help="模型名或别名")] = "",
    task_id: Annotated[str, typer.Option("--task-id", help="关联任务 ID")] = "",
    focus: Annotated[bool, typer.Option("--focus/--no-focus", help="是否请求将新窗口切到前台")] = True,
    manual: Annotated[str | None, typer.Option("--manual", help="在本终端执行已登记的拉起编号")] = None,
) -> None:
    """在本机拉起一个新的 Codex 或 Claude Code 交互会话。"""
    if manual is not None:
        if (host or prompt is not None or cwd or where.value != "auto" or account_dir or model or task_id or not focus):
            _fail("--manual 只接受已有的拉起编号，请勿同时指定新请求参数。")
        _manual(manual)
    if host is None or prompt is None:
        _fail("新请求必须给出宿主和 --prompt。已有拉起编号请用 --manual。")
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
