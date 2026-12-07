"""The API's port file, read one way by the CLI, the MCP server and the API (the hooks: hook_core, I1).

Standard library only at import, so aiteam.data_dir_migration can use it.
"""

from __future__ import annotations

from pathlib import Path


def read_api_port(port_file: Path | str | None = None) -> int | None:
    """The port in ``port_file`` (default: the data directory's); None unless it holds one from 1 to 65535."""
    try:
        if port_file is None:
            from aiteam.paths import api_port_file

            port_file = api_port_file()
        port = int(Path(port_file).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):  # no data directory (DataDirMissing), no file, not a number
        return None
    return port if 0 < port < 65536 else None
