"""Reserve the API listener before loading the application."""

from __future__ import annotations

import ipaddress
import os
import socket
from functools import partial
from typing import TYPE_CHECKING

from aiteam.paths import API_HOST, api_url_for, is_loopback_host
from aiteam.session_env import scrub_process_env

if TYPE_CHECKING:
    from uvicorn import Config

    from aiteam.types import RuntimeManager

_ALL_INTERFACES = "0.0.0.0"
# An open event stream (a Codex window holds one) never ends by itself. Without a limit
# the server waits for it, and the stop outlasts the system manager's and the updater's patience.
_UNATTENDED_STOP_SECONDS = 5
_UNATTENDED = ("on_demand", "resident")


def check_address(host: str, port: int, manager: str, *, allow_zero: bool = False) -> str:
    """Normalize loopback addresses and reserve wildcard listening for explicit foreground launches."""
    host = host.lower().rstrip(".").removeprefix("[").removesuffix("]")
    if host == "localhost":
        host = API_HOST
    wildcard = host == _ALL_INTERFACES and manager == "foreground"
    minimum_port = 0 if allow_zero or manager == "foreground" else 1
    if not minimum_port <= port <= 65535 or not (wildcard or is_loopback_host(host)):
        raise ValueError(f"本机服务的监听地址无效（{host}:{port}）。")
    return str(ipaddress.ip_address(host))


def listener_url(host: str, port: int) -> str:
    """Clients reach an IPv4 wildcard listener through loopback."""
    if host in (API_HOST, _ALL_INTERFACES):
        return api_url_for(port)
    address = f"[{host}]" if ":" in host else host
    return f"http://{address}:{port}"


def bind_listener(host: str, port: int) -> socket.socket:
    """Return an exclusive TCP listener. Its caller is responsible for closing it."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    listener = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Allow restart after earlier connections entered TIME_WAIT. Calling
            # listen prevents a second socket with REUSEADDR from binding here.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen()
    except BaseException:
        listener.close()
        raise
    return listener


def adopt_listener(fd: int, host: str, port: int) -> socket.socket:
    """Take ownership of the inherited TCP listener and verify the requested address."""
    listener = socket.socket(fileno=fd)
    try:
        actual = listener.getsockname()
        if (
            listener.family not in (socket.AF_INET, socket.AF_INET6) or listener.type != socket.SOCK_STREAM
            or not port or actual[:2] != (host, port)
        ):
            raise OSError(f"继承的监听套接字（{actual}）与申请地址（{host}:{port}）不符。")
        # This is idempotent on a listener and also rejects connected sockets.
        # Darwin does not expose SO_ACCEPTCONN through getsockopt.
        listener.listen()
        listener.set_inheritable(False)
    except BaseException:
        listener.close()
        raise
    return listener


def _run(config: Config, sockets: list[socket.socket]) -> None:
    from uvicorn import Server
    from uvicorn.main import STARTUP_FAILURE

    class PublishingServer(Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            if self.started and (publish := self.lifespan.state.get("publish_runtime_address")):
                await publish()

    server = PublishingServer(config)
    try:
        server.run(sockets=sockets)
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(STARTUP_FAILURE)


def serve_listener(listener: socket.socket, *, manager: RuntimeManager, reload: bool = False) -> None:
    """Serve on the reserved socket, including after a development reload."""
    scrub_process_env()
    # The managed listener always runs one worker, including when a supervisor
    # supplied its environment directly instead of using process.child_env().
    os.environ.pop("UVICORN_WORKERS", None)
    os.environ.pop("WEB_CONCURRENCY", None)
    host, port = listener.getsockname()[:2]
    os.environ["AITEAM_RUNTIME_URL"] = listener_url(host, port)
    from uvicorn import Config
    from uvicorn.supervisors import ChangeReload

    config = Config(
        "aiteam.api.app:create_app", host=host, port=port, factory=True, reload=reload, workers=1,
        timeout_graceful_shutdown=_UNATTENDED_STOP_SECONDS if manager in _UNATTENDED else None,
    )
    if config.should_reload:
        ChangeReload(config, target=partial(_run, config), sockets=[listener]).run()
    else:
        _run(config, [listener])
