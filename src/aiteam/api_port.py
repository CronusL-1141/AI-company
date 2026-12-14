"""The API's port file, read one way by the CLI, the MCP server and the API (the hooks: hook_core, I1).

Standard library only at import, so aiteam.data_dir_migration can use it.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit


def loopback_address(url: str, *, allow_zero: bool = False) -> tuple[str, int]:
    """Parse the explicit TCP endpoint managed by the local runtime."""
    from aiteam.paths import API_HOST, is_loopback_host

    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    if (parts.scheme == "http" and host and is_loopback_host(host)
            and port is not None and (port > 0 or allow_zero)
            and parts.username is None and parts.password is None
            and not parts.query and not parts.fragment and parts.path in ("", "/")):
        return (API_HOST if host == "localhost" else host), port
    raise ValueError("expected a loopback HTTP endpoint with an explicit port")


def write_api_port(port: int, port_file: Path | None = None) -> None:
    """Atomically publish the port for older readers after checking ownership."""
    from aiteam.atomic_write import write_text_atomically
    from aiteam.paths import api_port_file

    if type(port) is not int or not 0 < port < 65536:
        raise ValueError("invalid API port")
    write_text_atomically(port_file or api_port_file(), str(port), fsync=True)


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
