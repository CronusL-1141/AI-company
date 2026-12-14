"""Adapt the shared API runtime to stdio session startup."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from aiteam.api.lifecycle_diagnostics import record_lifecycle_event as _record_event
from aiteam.paths import DEFAULT_API_PORT, os_data_dir

if TYPE_CHECKING:
    from aiteam.types import RuntimeStatus

logger = logging.getLogger(__name__)
_DEFAULT_PORT = DEFAULT_API_PORT
_UNANSWERED_API_WAIT_SECONDS = 15
_JOURNAL_REASONS = {
    "missing_data_dir": "data_dir_missing",
    "port_occupied": "port_held_by_other_program",
}


class ApiStartup(NamedTuple):
    """The result of the single startup attempt made by a stdio session."""

    reason: str
    held_message: str = ""
    status: RuntimeStatus | None = None

    @property
    def held(self) -> bool:
        return bool(self.held_message)


def _debug_log(message: str) -> None:
    try:
        with (os_data_dir() / "mcp-debug.log").open("a", encoding="utf-8") as stream:
            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            stream.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass


def _ensure_api_running() -> ApiStartup:
    """Give all startup probes, lock waits and launches one shared budget."""
    _record_event("api.autostart.begin")
    if os.environ.get("AITEAM_API_URL"):
        _record_event("api.autostart.skipped", reason="manual_api_url")
        return ApiStartup("manual_api_url")

    from aiteam import runtime

    status = runtime.ensure(
        capability="api", timeout=_UNANSWERED_API_WAIT_SECONDS, default_port=_DEFAULT_PORT,
    )
    reason = status.reason or ("started" if status.started else status.state)
    if status.ok and status.state == "running":
        if status.message:
            logger.info("%s", status.message)
        return ApiStartup(reason, status=status)

    fields = {name: value for name, value in {"port": status.port, "target_pid": status.pid}.items()
              if value is not None}
    _record_event("api.autostart.skipped", reason=_JOURNAL_REASONS.get(reason, reason), **fields)
    message = status.message or "本机服务尚未就绪。稍后重试，持续异常时运行 aiteam service restart。"
    _debug_log(message)
    logger.warning("AI Team OS API 不可用（%s）：%s", reason, message)
    return ApiStartup(reason, message, status)


def inspect_stdio_runtime(status: RuntimeStatus, timeout: float) -> RuntimeStatus:
    """Rediscover this session's database without starting or switching providers."""
    from aiteam import runtime

    db_path = Path(status.db_path) if status.db_path else None
    current = runtime.inspect(db_path=db_path, capability="api", timeout=timeout, default_port=_DEFAULT_PORT)
    if status.db_path and not current.db_path:
        return current.model_copy(update={"db_path": status.db_path})
    return current
