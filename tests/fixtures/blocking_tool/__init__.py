"""Install a blocking tool at the isolated stdio and HTTP entry points."""

import asyncio
from functools import wraps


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


def with_blocking_tool(register_all):
    @wraps(register_all)
    def register_with_blocking_tool(mcp, **kwargs):
        registered = register_all(mcp, **kwargs)
        register_blocking_tool(mcp)
        return registered

    return register_with_blocking_tool
