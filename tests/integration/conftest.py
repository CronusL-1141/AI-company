"""集成测试 — pytest fixtures.

每个测试使用独立的临时SQLite数据库，通过FastAPI TestClient执行端到端测试。
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.loop.task_wall_engine import TaskWallEngine
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository


@pytest.fixture()
def integration_client(migrated_db_url):
    """创建集成测试客户端，每个测试独立的已迁移 SQLite 数据库（tests/migrated_database.py）."""
    # 初始化独立的存储层
    repo = StorageRepository(db_url=migrated_db_url)
    asyncio.get_event_loop().run_until_complete(repo.init_db())
    memory = MemoryStore(repository=repo)
    manager = TeamManager(repository=repo, memory=memory)

    # 注入到deps模块（含EventBus、TaskWallEngine）
    event_bus = EventBus(repo=repo)
    task_wall_engine = TaskWallEngine(repo=repo)
    deps._repository = repo
    deps._memory_store = memory
    deps._event_bus = event_bus
    deps._manager = manager
    deps._task_wall_engine = task_wall_engine

    app = create_app()

    # 覆盖lifespan：测试中不需要自动init/cleanup
    @asynccontextmanager
    async def test_lifespan(app):
        yield

    app.router.lifespan_context = test_lifespan

    # A loopback base URL: the API answers only Hosts that name this machine
    # (aiteam.api.local_boundary), and TestClient's default is "testserver".
    client = TestClient(app, base_url="http://127.0.0.1")
    yield client

    # 清理
    asyncio.get_event_loop().run_until_complete(close_db())
    deps._repository = None
    deps._memory_store = None
    deps._event_bus = None
    deps._manager = None
    deps._task_wall_engine = None


@pytest.fixture()
def repo_and_client(integration_client):
    """同时提供repository和client，用于需要直接操作数据库的测试."""
    return deps._repository, integration_client


@pytest.fixture
def blocking_mcp(tmp_path):
    from .test_mcp_process_groups import _isolated_mcp

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        with _isolated_mcp(tmp_path, "autostart", blocking_tool=True) as runtime:
            yield runtime, listener
