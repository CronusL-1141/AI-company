"""Resolve an explicit launch to a registered project and validated arguments."""

from __future__ import annotations

import asyncio
import re
from typing import NoReturn
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool

from aiteam.api.language import resolve_language
from aiteam.api.project_context import existing_directory, registered_directory
from aiteam.api.task_ids import resolve_task_reference
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.types import LaunchHost, LaunchSource, LaunchWhere, Project, SessionLaunch

_MODEL = re.compile(r"[a-zA-Z0-9._\[\]:/-]{1,64}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


def reject(reason: str, message: str, status: int = 422) -> NoReturn:
    raise HTTPException(status_code=status, detail={"reason": reason, "message": message})


class LaunchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: LaunchHost
    cwd: str
    prompt: str
    where: LaunchWhere = "auto"
    account_dir: str = ""
    model: str = ""
    task_id: str = ""
    focus: StrictBool = False

    def check_text(self) -> None:
        if not 1 <= len(self.prompt) <= 8000 or _CONTROL.search(self.prompt):
            reject("prompt_invalid", "第一句话须为 1 至 8000 个字符，只允许换行和制表符作为控制字符。")
        if self.model and not _MODEL.fullmatch(self.model):
            reject("model_invalid", "模型名最多 64 个字符，仅限英文字母、数字和 ._-[]:/。")


class SessionLaunchView(SessionLaunch):
    manual_command: str = ""
    notice: str = ""


def _resolve_paths(body: LaunchRequest, projects: list[Project]) -> tuple[Project, str, str]:
    match, cwd = registered_directory(body.cwd, projects)
    if cwd is None or match is None:
        reject("cwd_not_in_project", "请选择已登记项目内存在的工作目录，使用绝对路径。")
    account = existing_directory(body.account_dir) if body.account_dir else None
    if body.account_dir and account is None:
        reject("account_unknown", "指定的账号目录不存在。")
    return match, str(cwd), str(account) if account else ""


async def _task_id(repo: StorageRepository, project_id: str, task_id: str) -> str:
    if not task_id:
        return ""
    scoped = StorageRepository(repo.db_url, project_scope=project_id)
    try:
        resolved = await resolve_task_reference(task_id, scoped)
    except HTTPException as exc:
        if exc.status_code == 409:
            raise
        reject("task_not_found", "请指定当前项目的任务。")
    task = await repo.get_task(resolved, include_memos=False)
    if task is None or task.project_id != project_id:
        reject("task_not_found", "请指定当前项目的任务。")
    return task.id


async def resolve(
    body: LaunchRequest, repo: StorageRepository, source: LaunchSource, from_session: str,
) -> tuple[SessionLaunch, str]:
    body.check_text()
    project, cwd, account = await asyncio.to_thread(_resolve_paths, body, await repo.list_projects())
    task_id = await _task_id(repo, project.id, body.task_id)
    identity = await ChannelIdentityStore(repo.db_url).get(from_session) if from_session else None
    row = SessionLaunch(
        host=body.host, cwd=cwd, project_id=project.id, prompt=body.prompt,
        where=body.where, account_dir=account, model=body.model, task_id=task_id,
        source=source, source_name=identity.base_name if identity else "", source_session_id=from_session,
        session_id=str(uuid4()) if body.host == "claude_code" else None,
    )
    language = await resolve_language(cwd=project.root_path, host="cc" if row.host == "claude_code" else "codex")
    return row, language["effective"]
