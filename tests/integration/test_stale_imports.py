"""A running server keeps one generation of Python code across an in-place update."""

from __future__ import annotations

import asyncio
import shutil
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from .service_machine import SOURCE, StdioMCP
from .service_machine import machine as machine  # noqa: F401 - pytest fixture
from .test_mcp_http_sharing import _call, _connect


@pytest.fixture
def installation(machine):
    with TemporaryDirectory(dir=machine.root) as directory:
        source = Path(directory) / "src"
        shutil.copytree(SOURCE / "aiteam", source / "aiteam", ignore=shutil.ignore_patterns("__pycache__"))
        machine.register(machine.port)
        yield source


def _upgrade(source, *, new_dependency):
    # The transport is already resident. The integrity check is imported on first use.
    # Like a fast-forward on a release branch, this does not change __version__.
    package = source / "aiteam"
    transport = package / "runtime" / "transport.py"
    transport.write_text(transport.read_text() + "\nnew_window_size = 17\n")
    late = package / "json_integrity.py"
    update = ("from aiteam.runtime.transport import new_window_size as ROW_WINDOW"
              if new_dependency else "ROW_WINDOW = 17")
    late.write_text(late.read_text() + "\n" + update + "\n")


async def _http_health(machine):
    async with httpx.AsyncClient(base_url=machine.url, trust_env=False, timeout=45) as client:
        await _connect(client, machine.root)
        response = await _call(client, 2, "os_health_check")
        assert not response["result"].get("isError"), response
        return response["result"]["structuredContent"]


@pytest.mark.parametrize("new_dependency", [True, False], ids=["import-error", "silent-mix"])
def test_http_mcp_keeps_the_startup_code_until_an_explicit_restart(machine, installation, new_dependency):
    # Given a live service, replace Python files in its own installation.
    original = machine.start_api(source=installation)
    try:
        machine.register_project()
        _upgrade(installation, new_dependency=new_dependency)
        # When HTTP MCP first requests that feature, both calls still run the old version.
        for _ in range(2):
            data = asyncio.run(_http_health(machine))
            assert data["json_integrity"]["row_window"] == 10_000
            assert "重启" in data["source_update"]
            assert machine.wait_answering()["pid"] == original.pid
    finally:
        machine.stop_api(original)

    # Only the user's explicit restart takes the new code and clears the message.
    new = machine.start_api(source=installation)
    try:
        data = asyncio.run(_http_health(machine))
        assert data["json_integrity"]["row_window"] == 17
        assert "source_update" not in data
    finally:
        machine.stop_api(new)


def test_stdio_keeps_its_own_startup_code(machine, installation):
    api = machine.start_api(source=installation)
    try:
        machine.register_project()
        with closing(StdioMCP(machine, "stdio", source=installation)) as client:
            client.initialize()
            _upgrade(installation, new_dependency=False)
            data = client.call_tool("os_health_check", {})
            assert data["json_integrity"]["row_window"] == 10_000
            assert "MCP" in data["source_update"]
            assert machine.wait_answering()["pid"] == api.pid
    finally:
        machine.stop_api(api)
