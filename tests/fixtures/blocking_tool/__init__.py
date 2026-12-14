"""Install a blocking tool at the isolated HTTP and stdio entry points."""

import asyncio
import runpy
import subprocess
from unittest.mock import patch


def register_blocking_tool(mcp):
    @mcp.tool()
    async def test_block_until_released(port: int) -> dict[str, str]:
        """Wait for the test's loopback peer to send one line or cancel the call."""
        from aiteam.mcp._base import _resolve_project_id

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            line = await reader.readline()
            return {"released": line.decode().rstrip("\n"), "project_id": _resolve_project_id("")}
        finally:
            writer.close()
            await writer.wait_closed()


def create_app():
    from aiteam.api.app import create_app as create_production_app
    from aiteam.mcp.server import mcp

    register_blocking_tool(mcp)
    return create_production_app()


def run_stdio(production_api_factory: str, blocking_api_factory: str) -> None:
    from aiteam.mcp import _autostart, tools

    register_all = tools.register_all
    ensure_api_running = _autostart._ensure_api_running
    spawn = subprocess.Popen

    def register_with_blocking_tool(mcp, **kwargs):
        register_all(mcp, **kwargs)
        register_blocking_tool(mcp)

    def spawn_with_blocking_api(command, *args, **kwargs):
        if command[1:4] == ["-m", "uvicorn", production_api_factory]:
            command = [*command[:3], blocking_api_factory, *command[4:]]
        return spawn(command, *args, **kwargs)

    def ensure_blocking_api_running():
        # Keep normal autostart, including PID tracking and isolation flags.
        with patch.object(subprocess, "Popen", spawn_with_blocking_api):
            return ensure_api_running()

    with (
        patch.object(_autostart, "_ensure_api_running", ensure_blocking_api_running),
        patch.object(tools, "register_all", register_with_blocking_tool),
    ):
        runpy.run_module("aiteam.mcp.server", run_name="__main__")
