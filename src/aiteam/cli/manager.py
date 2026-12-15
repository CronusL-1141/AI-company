"""Direct storage access for CLI operations with distinct local semantics."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, TypeVar

from aiteam.database_path import sqlite_url
from aiteam.paths import resolve_data_dir

if TYPE_CHECKING:
    from aiteam.orchestrator.team_manager import TeamManager

T = TypeVar("T")


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine in a synchronous CLI environment."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is None:
        return asyncio.run(coro)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor() as pool:
        return pool.submit(asyncio.run, coro).result()


def get_local_manager() -> TeamManager:
    """Open the same database the runtime would select, without starting an API."""
    try:
        from aiteam.memory.store import MemoryStore
        from aiteam.orchestrator.team_manager import TeamManager
        from aiteam.runtime.registry import check_migration, selected_db, startup_lock
        from aiteam.storage.repository import StorageRepository
    except ImportError as e:
        raise RuntimeError(
            f"依赖模块尚未实现: {e}。请确保 storage、memory、orchestrator 模块已正确安装。"
        ) from e

    db_path = selected_db()
    repo = StorageRepository(db_url=sqlite_url(db_path))
    # Serialize the check and first open with the migration's stop step. Its
    # database-holder check then covers the open connection during task runs.
    # An explicit database works even before there is an OS data directory.
    lock = nullcontext() if resolve_data_dir().mode == "missing" else startup_lock(db_path, time.monotonic() + 30)
    with lock:
        check_migration(db_path)
        run_async(repo.init_db())
    return TeamManager(repository=repo, memory=MemoryStore(repository=repo))
