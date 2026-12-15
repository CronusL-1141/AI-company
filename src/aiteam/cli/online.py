"""Read the CLI's database through the shared local API."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError

from aiteam import runtime
from aiteam.database_path import DATABASE_HEADER
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER
from aiteam.types import Agent, DashboardTeamSummary, Task, Team, TeamStatusSummary

T = TypeVar("T")
logger = logging.getLogger(__name__)


class LocalApiError(RuntimeError):
    """A local service or request failure, with the API's error code when available."""

    def __init__(self, message: str, *, code: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def has_team_path(selector: str) -> bool:
    """A team route can represent only one nonempty decoded path segment."""
    return bool(selector) and "/" not in selector


def _team_path(selector: str) -> str:
    segment = quote(selector, safe="")
    if segment in (".", ".."):
        segment = segment.replace(".", "%2E")
    return f"/api/teams/{segment}"


@contextmanager
def open_local_api() -> Iterator[LocalApi]:
    """Bind this CLI command to one local listener and the selected database.

    Explicit API URLs are connection-only. The runtime checks the address and
    database before the first command request. A replacement server checks the
    same database on each request.
    """
    configured = os.environ.get("AITEAM_API_URL", "")
    status = runtime.inspect(url=configured) if configured else runtime.ensure()
    if not status.ok or status.state != "running" or not status.db_path:
        raise LocalApiError(status.message or "无法确认本机 API 使用的数据库。")
    with httpx.Client(
        base_url=status.url,
        headers={DATABASE_HEADER: quote(status.db_path, safe=""), CONTRACT_HEADER: str(API_CONTRACT)},
        trust_env=False,
        follow_redirects=False,
        timeout=30,
    ) as client:
        yield LocalApi(client)


class LocalApi:
    """The header-less project scope used by the original CLI reads."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def _get(self, path: str, **query: int) -> dict[str, Any]:
        try:
            response = self._client.get(path, params=query)
        except httpx.RequestError as exc:
            raise LocalApiError(f"本机 API 请求失败: {exc}") from exc

        invalid = f"本机 API 返回无效响应（HTTP {response.status_code}）。"
        try:
            body = response.json()
        except ValueError as exc:
            raise LocalApiError(invalid) from exc
        if not isinstance(body, dict):
            raise LocalApiError(invalid)
        if not response.is_success or body.get("success") is not True:
            detail = body.get("detail")
            code = body.get("error")
            raise LocalApiError(
                detail if isinstance(detail, str) and detail else invalid,
                code=code if isinstance(code, str) else "",
                status_code=response.status_code,
            )
        if "data" not in body:
            raise LocalApiError(invalid)
        return body

    def _read(self, path: str, model: type[T]) -> T:
        return TypeAdapter(model).validate_python(self._get(path)["data"])

    def list_teams(self) -> list[Team]:
        return self._read("/api/teams", list[Team])

    def get_team(self, selector: str) -> Team:
        return self._read(_team_path(selector), Team)

    def get_team_status(self, selector: str) -> TeamStatusSummary:
        return self._read(f"{_team_path(selector)}/status", TeamStatusSummary)

    def get_dashboard_summary(self) -> list[DashboardTeamSummary] | None:
        """Return the batched counts, or None when the service predates them."""
        try:
            return self._read("/api/teams/dashboard/summary", list[DashboardTeamSummary])
        except LocalApiError as exc:
            if exc.status_code != 404:
                raise
            logger.debug("本机 API 缺少团队状态汇总接口: %s", exc)
        except ValidationError as exc:
            missing_totals = all(
                error["type"] == "missing" and error["loc"][-1:] == ("total_task_count",)
                for error in exc.errors()
            )
            if not missing_totals:
                raise
            logger.debug("本机 API 的团队状态汇总缺少总任务数。")
        return None

    def list_agents(self, selector: str) -> list[Agent]:
        path = f"{_team_path(selector)}/agents"
        adapter = TypeAdapter(list[Agent])
        agents: list[Agent] = []
        while True:
            body = self._get(path, limit=200, offset=len(agents))
            page = adapter.validate_python(body["data"])
            agents.extend(page)
            if body.get("has_more") is False:
                return agents
            if body.get("has_more") is not True or not page:
                raise LocalApiError("本机 API 返回无效的 Agent 分页。")

    def list_tasks(self, team_id: str) -> list[Task]:
        return self._read(f"{_team_path(team_id)}/tasks", list[Task])

    def get_task(self, task_id: str) -> Task:
        return self._read(f"/api/tasks/{task_id}", Task)
