"""Preflight a replacement and retire an identified local API."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import subprocess
import sys
import tempfile
import time
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request

import psutil

from aiteam.paths import API_HOST, CONTRACT_REFUSED_STATUS, DATA_DIR_ENV, is_loopback_host
from aiteam.runtime import identity, legacy, process, provider, registry, termination
from aiteam.runtime.inspection import listening
from aiteam.runtime.listeners import UnverifiedListenersError
from aiteam.runtime.readiness import incompatible
from aiteam.runtime.transport import database_headers, open_api, refused_response
from aiteam.storage.local_service import service_owner, service_running
from aiteam.storage.schema_generation import SchemaTooNew, checked_reader
from aiteam.types import AgentStatus, RuntimeProvider, RuntimeStatus, TeamStatus

logger = logging.getLogger(__name__)
_TEAM_STATES = frozenset(item.value for item in TeamStatus)
_AGENT_STATES = frozenset(item.value for item in AgentStatus)

# Import from the candidate installation and check the existing database using
# its own read-only schema reader. The factory is never called.
_CHECK_SOURCE = """
import json
from pathlib import Path
import sys
import aiteam
import aiteam.api.app as app
import aiteam.runtime.serve as serve
from aiteam.api.contract import CONTRACT_WINDOW
from aiteam.storage.schema_generation import SCHEMA_GENERATION, refuse_newer

assert callable(app.create_app)
assert callable(serve.main)
refuse_newer(Path(sys.argv[1]))
print(json.dumps({
    'source_file': str(Path(app.__file__).resolve()),
    'launcher_file': str(Path(serve.__file__).resolve()),
    'version': aiteam.__version__,
    'schema_generation': SCHEMA_GENERATION,
    'contract': CONTRACT_WINDOW.model_dump(),
}))
"""


def _remaining(deadline: float | None, cap: float) -> float:
    return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))


def _error(reason: str, detail: str) -> dict[str, Any]:
    return {"success": False, "error": reason, "detail": detail}


def preflight(source_root: str, port: int, *, host: str = API_HOST, db_path: Path | None = None,
              deadline: float | None = None, target: RuntimeProvider | None = None,
              limit: float = 20) -> dict[str, Any]:
    """Import a target API in isolation and check the real database without writing it."""
    try:
        db = registry.selected_db(db_path)
        target = target or provider.select(db, source_root)
        provider.validate(target)
        command = process.command(port, host=host, provider=target)
        working_directory = process.working_directory(target)
        with tempfile.TemporaryDirectory(prefix="aiteam-restart-check-") as temporary:
            env = process.child_env(Path(temporary) / "preflight.db", provider=target)
            env[DATA_DIR_ENV] = temporary
            timeout = _remaining(deadline, limit)
            if not timeout:
                return _error("startup_timeout", "服务启动来源预检已超时，保留原服务。")
            checked = subprocess.run(
                [target.python, "-B", "-c", _CHECK_SOURCE, str(db)],
                env=env, cwd=working_directory, capture_output=True, text=True,
                timeout=timeout, check=True,
            )
        actual = json.loads(checked.stdout.splitlines()[-1])
        code_root = Path(target.code_root).resolve()
        for key, relative in (("source_file", "aiteam/api/app.py"), ("launcher_file", "aiteam/runtime/serve.py")):
            if Path(actual[key]) != (code_root / relative).resolve():
                raise ValueError("候选进程实际导入的代码与登记来源不一致。")
        if not isinstance(actual["version"], str) or not actual["version"]:
            raise ValueError("候选安装没有报告版本。")
        if denied := incompatible(actual["contract"], actual["version"], target):
            return denied.model_dump(mode="json")
    except subprocess.CalledProcessError as exc:
        lines = (exc.stderr or "").strip().splitlines()
        return _error("preflight_failed", lines[-1] if lines else str(exc))
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError, IndexError, KeyError) as exc:
        return _error("preflight_failed", str(exc))

    return {
        "success": True,
        "source_file": actual["source_file"],
        "source_root": str(code_root.parent if code_root.name == "src" else code_root),
        "interpreter": target.python,
        "provider": target.model_dump(),
        "port": port,
        "command": command,
        "version": actual["version"],
        "schema_generation": actual["schema_generation"],
        "contract": actual["contract"],
    }


def _local_json(url: str, path: str, db: Path | None, timeout: float, *,
                target: RuntimeStatus | None = None) -> dict | None:
    if not timeout:
        return None
    headers = database_headers(str(db)) if db is not None else {}
    if target is not None:
        headers.update({
            "Content-Type": "application/json",
            "X-AITeam-Expected-PID": str(target.pid),
            "X-AITeam-Expected-Created-At": str(target.created_at),
        })
    req = Request(url + path, headers=headers, data=b"{}" if target is not None else None)
    try:
        with open_api(req, timeout) as response:
            payload = json.loads(response.read(8 * 1024 * 1024 + 1))
    except HTTPError as exc:
        with exc:
            if exc.code == CONTRACT_REFUSED_STATUS:
                try:
                    return refused_response(exc.code, exc.read(64 * 1024)) or {}
                except (OSError, HTTPException):
                    return {}
        return {}
    except (OSError, HTTPException) as exc:
        logger.debug("Service control request %s failed: %s", path, type(exc).__name__)
        return None
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _list_rows(payload: dict | None) -> list[dict] | None:
    if payload and payload.get("error") == "contract_mismatch" and isinstance(payload.get("detail"), str):
        raise registry.RuntimeConflict("contract_mismatch", payload["detail"], response=payload)
    if not payload or payload.get("success") is not True:
        return None
    rows = payload.get("data")
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def _team_busy_count(url: str, team_id: str, db: Path | None, deadline: float | None) -> int | None:
    path = f"/api/teams/{quote(team_id, safe='')}/agents"
    busy = offset = 0
    total = None
    agent_ids: set[str] = set()
    while True:
        payload = _local_json(url, f"{path}?limit=200&offset={offset}", db, _remaining(deadline, 3))
        rows = _list_rows(payload)
        if rows is None or payload.get("offset") != offset or type(payload.get("total")) is not int:
            return None
        reported_total = payload["total"]
        if total is None:
            total = reported_total
        next_offset = offset + len(rows)
        if reported_total != total or next_offset > total or payload.get("has_more") is not (next_offset < total):
            return None
        for agent in rows:
            agent_id, status = agent.get("id"), agent.get("status")
            if (not isinstance(agent_id, str) or not agent_id or agent_id in agent_ids
                    or not isinstance(status, str) or status not in _AGENT_STATES):
                return None
            agent_ids.add(agent_id)
            busy += status == "busy"
        if next_offset == total:
            return busy
        if not rows:
            return None
        offset = next_offset


def _busy_through_api(port: int, host: str, db_path: Path | None, deadline: float) -> int | None:
    host = host.lower().rstrip(".").strip("[]")
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    url = "http://" + authority
    payload = _local_json(url, "/api/teams", db_path, _remaining(deadline, 3))
    teams = _list_rows(payload)
    if teams is None or payload.get("total") != len(teams):
        return None
    busy_total = 0
    for team in teams:
        status = team.get("status")
        if not isinstance(status, str) or status not in _TEAM_STATES:
            return None
        if status != "active":
            continue
        team_id = team.get("id")
        if not isinstance(team_id, str) or not team_id:
            return None
        busy = _team_busy_count(url, team_id, db_path, deadline)
        if busy is None:
            return None
        busy_total += busy
    return busy_total


def busy_in_database(database: Path | None, deadline: float) -> int | None:
    """Count the active teams' busy members without calling back into the API."""
    if not database or not database.is_file():
        return None
    try:
        with checked_reader(database, timeout=_remaining(deadline, 1)) as reader:
            total = 0
            for team, agent, count in reader.execute(
                "SELECT t.status, a.status, COUNT(*) FROM teams t JOIN agents a ON t.id = a.team_id "
                "GROUP BY t.status, a.status"
            ):
                if team not in _TEAM_STATES or agent not in _AGENT_STATES:
                    return None
                if team == TeamStatus.ACTIVE and agent == AgentStatus.BUSY:
                    total += count
            return total
    except (sqlite3.Error, OSError, SchemaTooNew):
        return None


def guard_idle(port: int, *, force: bool = False, host: str = API_HOST, db_path: Path | None = None,
               deadline: float | None = None, offline: bool = False, replacing: bool = True) -> dict[str, Any] | None:
    """Check every active team. Only explicit recovery uses a local SQLite snapshot."""
    if force:
        return None
    if deadline is None:
        deadline = time.monotonic() + 10
    busy_total = None
    if is_loopback_host(host):
        if offline:
            busy_total = busy_in_database(db_path, deadline)
        else:
            try:
                busy_total = _busy_through_api(port, host, db_path, deadline)
            except registry.RuntimeConflict as exc:
                return exc.detail.get("response") or _error(exc.reason, str(exc))
    hint = ("确需重启可运行 aiteam service restart --force。" if replacing
            else "确需停止可运行 aiteam service stop --force。")
    if busy_total is None:
        return _error("busy_status_unverified", f"无法确认会话是否仍在工作。请稍后重试，{hint}")
    if busy_total:
        return {**_error("busy_agents", f"{busy_total} 个会话正在工作。{hint}"), "busy_count": busy_total}
    return None


def pin_process(
    db: Path, status: RuntimeStatus, deadline: float, *, require_lock: bool = False,
) -> psutil.Process | None:
    """Match the process birth, current listener, owner and open database."""
    if status.pid is None or status.created_at is None or not _remaining(deadline, 1):
        return None
    _, port = registry.local_address(status.url)
    try:
        candidate = psutil.Process(status.pid)
        if (candidate.create_time() != status.created_at
                or identity.api_process_identity(candidate.pid) != status.created_at):
            return None
        timeout = _remaining(deadline, 2)
        if not timeout or not legacy.database_holder(candidate.pid, db, timeout):
            return None
        timeout = _remaining(deadline, 3)
        if not timeout or identity.listener_pids(port, timeout=timeout) != {candidate.pid}:
            return None
        locked = service_running(db)
        if (locked and service_owner(db) != candidate.pid) or (require_lock and not locked):
            return None
        if _remaining(deadline, 1) and candidate.is_running():
            return candidate
    except (psutil.Error, OSError, UnverifiedListenersError, registry.RuntimeConflict) as exc:
        logger.debug("Cannot pin API on port %s: %s", port, type(exc).__name__)
    return None


def _process_exited(candidate: psutil.Process) -> bool:
    try:
        if not candidate.is_running():
            return True
        if candidate.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return False
        # On Linux the leader can be a zombie while other threads still share the service lock FD.
        return sys.platform != "linux" or candidate.num_threads() == 1
    except psutil.ZombieProcess:
        return sys.platform != "linux"
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):
        return False


def _wait_exit(candidate: psutil.Process, deadline: float) -> bool:
    for _ in range(math.ceil(_remaining(deadline, 10) / 0.1)):
        if _process_exited(candidate):
            return True
        timeout = _remaining(deadline, 0.1)
        if not timeout:
            break
        time.sleep(timeout)
    return _process_exited(candidate)


def release_error(db: Path, status: RuntimeStatus, deadline: float) -> dict[str, Any] | None:
    """Require the old address and the per-database service lock to be free."""
    host, port = registry.local_address(status.url)
    if service_running(db):
        if sys.platform == "linux":
            owner = service_owner(db)
            recorded = f"锁文件记录的进程号为 {owner}" if owner else "持锁进程号未知"
            return _error("service_lock_held", f"数据库的服务锁仍被持有（{recorded}），已中止启动。")
        return _error("service_lock_held", "数据库的服务锁仍被持有，已中止启动。")
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        return _error("startup_timeout", "本机服务操作已超时。")
    if listening(host, port, timeout) is not False:
        return _error("port_occupied", f"无法确认原端口 {port} 已释放，已中止启动。")
    return None


_UNREADY_STOP_SECONDS = 5


def stop_unready(url: str, program: Path) -> None:
    """End the listeners of a release in *program* that never became ready for use.

    It served nobody, or could not read the data, so there is no task to protect. A hung startup
    ignores the first signal. Any other program keeps the port, and the next start reports it.
    """
    _, port = registry.local_address(url)
    try:
        listeners = identity.listener_pids(port, timeout=3)
    except UnverifiedListenersError as exc:
        logger.warning("Cannot list the listeners left on port %s: %s", port, exc)
        return
    for pid in listeners:
        try:
            candidate = psutil.Process(pid)
            if not Path(candidate.exe()).resolve().is_relative_to(program):
                continue
        except (psutil.Error, OSError) as exc:
            logger.warning("Cannot identify the listener PID=%s on port %s: %s", pid, port, type(exc).__name__)
            continue
        for kill in (False, True):
            termination.signal_api_process(candidate, kill=kill, reason="unready_release", port=port)
            if _wait_exit(candidate, time.monotonic() + _UNREADY_STOP_SECONDS):
                break


def stop_local_api(db: Path, status: RuntimeStatus, *, deadline: float,
                   allow_signal: bool = False) -> dict[str, Any]:
    """Use HTTP shutdown first. An explicit recovery may signal a verified stalled API."""
    unverified = _error("ownership_unverified", "无法核实原服务的进程、监听和数据库，未执行停止。")
    candidate = pin_process(db, status, deadline, require_lock=allow_signal)
    if candidate is None:
        return unverified
    # An API that recovered during preflight can still refuse the pinned request.
    # Only a transport failure allows the independently verified local fallback.
    response = _local_json(status.url, "/api/system/shutdown", db, _remaining(deadline, 1 if allow_signal else 3),
                           target=status)
    if response is None and allow_signal:
        if (to_stop := pin_process(db, status, deadline, require_lock=True)) is None:
            return unverified
        termination.signal_api_process(to_stop, kill=False, reason="explicit_restart", port=status.port)
        if not _wait_exit(candidate, time.monotonic() + _remaining(deadline, 5)):
            if (to_stop := pin_process(db, status, deadline, require_lock=True)) is None:
                return unverified
            termination.signal_api_process(to_stop, kill=True, reason="explicit_restart_escalation", port=status.port)
    elif not response or response.get("success") is not True or type(response.get("pid")) is not int:
        return _error("shutdown_failed", "原服务未确认停机，已中止重启。")
    elif response["pid"] != status.pid:
        return unverified

    if not _wait_exit(candidate, time.monotonic() + _remaining(deadline, 10)):
        return _error("shutdown_timeout", f"旧进程 {status.pid} 未在时限内退出，已中止重启。")
    if problem := release_error(db, status, deadline):
        return {**problem, "stopped": True, "old_pid": status.pid}
    return {"success": True, "old_pid": status.pid}
