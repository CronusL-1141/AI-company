"""Launch the selected installation with its own Python and the database's listener."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, chdir, contextmanager
from pathlib import Path

from aiteam.paths import API_HOST, DATA_DIR_ENV, os_data_dir
from aiteam.runtime import provider as providers
from aiteam.session_env import scrub_session_env
from aiteam.types import RuntimeCapability, RuntimeManager, RuntimeProvider


class ServiceProcess(subprocess.Popen):
    """An API subprocess and the concrete port reserved for it."""

    port: int


def command(port: int, *, host: str = API_HOST, provider: RuntimeProvider | None = None) -> list[str]:
    """The actual serving process arguments, except for an inherited descriptor."""
    source = provider or providers.current()
    return [source.python, "-m", source.launcher, "--host", host, "--port", str(port)]


def working_directory(provider: RuntimeProvider) -> Path:
    """The directory used for preflight and startup regardless of the caller's cwd."""
    return Path(provider.code_root)


def stderr_path(data_dir: Path | None = None) -> Path:
    """Diagnostics for detached service failures."""
    return (data_dir or os_data_dir()) / "api-stderr.log"


def child_env(db_path: Path, source_root: str = "", *, provider: RuntimeProvider | None = None,
              manager: RuntimeManager = "on_demand") -> dict[str, str]:
    source = provider or (providers.select(db_path, source_root) if source_root else providers.current())
    env = scrub_session_env()
    client_build = env.get("AITEAM_DESKTOP_VERSION_DIR")
    for key in ("PYTHONHOME", "__PYVENV_LAUNCHER__", "AITEAM_API_URL", "AITEAM_RUNTIME_URL",
                "UVICORN_WORKERS", "WEB_CONCURRENCY", "AITEAM_DESKTOP_ROOT", "AITEAM_DESKTOP_VERSION_DIR",
                "AITEAM_BUILD_ID"):
        env.pop(key, None)
    for key in (DATA_DIR_ENV, "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_PLUGIN_ROOT"):
        if value := env.get(key, "").strip():
            env[key] = str(Path(value).expanduser().resolve())
    env.update(
        AITEAM_DB_PATH=str(db_path.expanduser().resolve()),
        AITEAM_RUNTIME_MANAGER=manager,
        FASTMCP_CHECK_FOR_UPDATES="off",
        PYTHONPATH=source.code_root,
        PYTHONSAFEPATH="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if version := providers.desktop_version(source):
        env.update(
            AITEAM_DESKTOP_ROOT=str(version.parents[1]),
            AITEAM_DESKTOP_VERSION_DIR=str(version),
            AITEAM_BUILD_ID=version.name,
            PYTHONNOUSERSITE="1",
        )
    elif client_build:
        env.pop("PYTHONNOUSERSITE", None)
    return env


def spawn(
    port: int, *, db_path: Path, source_root: str = "", host: str = API_HOST,
    provider: RuntimeProvider | None = None,
    wrap_command: Callable[[list[str], tuple[int, ...]], list[str]] | None = None,
) -> ServiceProcess:
    """Spawn detached after reserving the exact listener on POSIX."""
    from aiteam.runtime.foreground import bind_listener, check_address
    from aiteam.runtime.registry import external_source

    host = check_address(host, port, "on_demand", allow_zero=True)
    target = provider or providers.select(db_path, source_root)
    providers.validate(target)
    data_dir = external_source(db_path)
    environment = child_env(db_path, provider=target)
    if data_dir:
        environment[DATA_DIR_ENV] = str(data_dir)
    inherited_fds: tuple[int, ...] = ()
    with ExitStack() as stack:
        if os.name == "nt":
            # The Windows child reserves its own socket before importing the app.
            if port == 0:
                with bind_listener(host, 0) as candidate:
                    port = candidate.getsockname()[1]
            options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            listener = stack.enter_context(bind_listener(host, port))
            port = listener.getsockname()[1]
            inherited_fds = (listener.fileno(),)
            options = {"start_new_session": True, "pass_fds": inherited_fds}
        args = command(port, host=host, provider=target)
        if inherited_fds:
            args.extend(("--fd", str(inherited_fds[0])))
        if wrap_command is not None:
            args = wrap_command(args, inherited_fds)
        stderr = stack.enter_context(stderr_path(data_dir).open("ab"))
        child = ServiceProcess(
            args, cwd=working_directory(target), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=stderr, env=environment, **options,
        )
        child.port = port
        return child


@contextmanager
def prepare_foreground(
    port: int | None, *, host: str, manager: RuntimeManager, db_path: Path | None,
    provider: RuntimeProvider | None = None, capability: RuntimeCapability = "api",
) -> Iterator[tuple[socket.socket, RuntimeProvider, dict[str, str]]]:
    """Resolve the source and reserve the listener under the foreground startup claim."""
    from aiteam.runtime import registry
    from aiteam.runtime.foreground import bind_listener, check_address, listener_url

    if os.environ.get("AITEAM_API_URL"):
        raise registry.RuntimeConflict("manual_api_url", "AITEAM_API_URL 指定的地址仅供连接。")
    from aiteam.runtime.coordinator import foreground_claim

    db = registry.selected_db(db_path)
    if port is None:
        from aiteam.runtime.inspection import preferred_url

        saved_host, port = registry.local_address(preferred_url(db))
        if host == API_HOST:
            host = saved_host
    try:
        host = check_address(host, port, manager)
    except ValueError as exc:
        raise registry.RuntimeConflict("address_conflict", str(exc)) from exc
    with ExitStack() as owner:
        with foreground_claim(listener_url(host, port), manager=manager, db_path=db) as claim:
            if manager == "resident":
                target = providers.managed(db, host, port, manager)
            else:
                target = providers.select(db, fallback=provider)
            env = child_env(db, provider=target, manager=manager)
            listener = owner.enter_context(bind_listener(host, port))
            if capability == "mcp":
                from aiteam.mcp.http_headers import mcp_installation_error

                if detail := mcp_installation_error(target.python, working_directory(target), env):
                    raise registry.RuntimeConflict("mcp_unavailable", detail)
            actual_host, actual_port = listener.getsockname()[:2]
            claim(listener_url(actual_host, actual_port))
        yield listener, target, env


def run_foreground(
    port: int | None, *, host: str = API_HOST, manager: RuntimeManager = "foreground",
    reload: bool = False, on_start: Callable[[str], None] | None = None,
    db_path: Path | None = None, provider: RuntimeProvider | None = None, capability: RuntimeCapability = "api",
) -> int:
    """Give the serving process its canonical module argv while retaining the console."""
    from aiteam.runtime.foreground import listener_url

    with prepare_foreground(port, host=host, manager=manager, db_path=db_path,
                            provider=provider, capability=capability) as (listener, target, env):
        actual_host, actual_port = listener.getsockname()[:2]
        if on_start:
            on_start(listener_url(actual_host, actual_port))
        return handoff_foreground(listener, target, env, reload=reload)


def handoff_foreground(listener: socket.socket, provider: RuntimeProvider, env: dict[str, str],
                       *, reload: bool) -> int:
    """Carry the open socket through exec on POSIX, or start an attached Windows child."""
    host, port = listener.getsockname()[:2]
    args = command(port, host=host, provider=provider)
    if reload:
        args.append("--reload")
    sys.stdout.flush()
    sys.stderr.flush()
    directory = working_directory(provider)
    clean = scrub_session_env(env)
    if os.name == "nt":
        listener.close()
        return subprocess.run(args, cwd=directory, env=clean).returncode
    listener.set_inheritable(True)
    args.extend(("--fd", str(listener.fileno())))
    with chdir(directory):
        os.execve(args[0], args, clean)
