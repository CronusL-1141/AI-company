"""Consume a stored launch inside the terminal opened for it or chosen by the user."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from aiteam.api.project_context import existing_directory, registered_directory
from aiteam.database_path import default_db_path
from aiteam.executables import ExecutableConfigError
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import Project, SessionLaunch

from . import files
from ._open_session_host import UnsupportedHostWrapperError, execute_host, find_host
from .views import failure_message


class _LaunchError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _validate_directories(row: SessionLaunch, projects: list[Project]) -> None:
    project, directory = registered_directory(row.cwd, projects)
    if project is None or project.id != row.project_id or str(directory) != row.cwd:
        raise _LaunchError("cwd_not_in_project")
    if row.account_dir and existing_directory(row.account_dir) is None:
        raise _LaunchError("account_unknown")


async def _validated_prompt(row: SessionLaunch, db_url: str) -> str:
    try:
        prompt = await files.read_launch_prompt(row)
    except FileNotFoundError as error:
        raise _LaunchError("launch_expired") from error
    except (OSError, ValueError) as error:
        raise _LaunchError("files_unavailable") from error
    finally:
        await files.cleanup_launch(row.id)
    projects = await StorageRepository(db_url).list_projects()
    await asyncio.to_thread(_validate_directories, row, projects)
    return prompt


def _run_host(row: SessionLaunch, prompt: str) -> int:
    try:
        program = find_host(row)
    except UnsupportedHostWrapperError as error:
        raise _LaunchError("host_cli_unsupported") from error
    except ExecutableConfigError as error:
        raise _LaunchError("host_cli_missing") from error
    if program is None:
        raise _LaunchError("host_cli_missing")
    try:
        return execute_host(program, row, prompt)
    except (OSError, ValueError) as error:
        raise _LaunchError("host_start_failed") from error


def _error(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code


def _consume(runner: asyncio.Runner, db_url: str, launch_id: str, manual: bool) -> int:
    store = SessionLaunchStore(db_url)
    row = runner.run(store.claim_open(launch_id, manual=manual))
    if row is None:
        return _error("找不到可执行的拉起记录，或该记录已使用。")
    try:
        prompt = runner.run(_validated_prompt(row, db_url))
        # The terminal can live indefinitely; leave no OS database connection open.
        runner.run(close_db())
        returncode = _run_host(row, prompt)
    except _LaunchError as error:
        runner.run(store.fail_open(launch_id, error.reason))
        return _error(failure_message(error.reason, "zh"))
    if returncode != 0:
        runner.run(store.fail_open(launch_id, "host_exited", exit_code=returncode))
        return _error(failure_message("host_exited", "zh"), returncode if returncode > 0 else 128 - returncode)
    return 0


def _existing_db_url(path: Path) -> str:
    # SQLite enforces existence at each connect, including after the host exits.
    # Let SQLAlchemy encode its own layer around the already-encoded SQLite URI.
    sqlite_uri = path.as_uri()
    url = str(URL.create("sqlite+aiosqlite", database=sqlite_uri, query={"mode": "rw", "uri": "true"}))
    if make_url(url).database != sqlite_uri:
        raise ValueError("SQLite path would change when opening the launch database")
    return url


def run_session(launch_id: str, *, manual: bool = False) -> int:
    """Open the recorded session in this terminal without starting a service."""
    if not files.valid_launch_id(launch_id):
        return _error("请输入完整有效的拉起编号。")
    try:
        path = default_db_path().absolute()
        if not path.is_file():
            return _error("找不到本次安装的数据库。")
        db_url = _existing_db_url(path)
        with asyncio.Runner() as runner:
            try:
                return _consume(runner, db_url, launch_id, manual)
            finally:
                runner.run(close_db())
    except (OSError, SQLAlchemyError, ValueError):
        return _error("无法读取或更新本次安装的拉起记录，请检查数据库。")
