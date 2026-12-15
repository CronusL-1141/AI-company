"""Open Linux terminals in an independent, transient systemd user service."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from aiteam import executables

_TERMINALS = (
    ("xdg-terminal-exec", ("--",)),
    ("x-terminal-emulator", ("-e",)),
    ("gnome-terminal", ("--window", "--")),
    ("konsole", ("--separate", "-e")),
    ("xfce4-terminal", ("--window", "--execute")),
    ("ptyxis", ("--new-window", "--")),
    ("xterm", ("-e",)),
)
_MANAGER_QUERY = (
    "--user", "--json=short", "get-property",
    "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
    "org.freedesktop.systemd1.Manager", "Environment",
)
_DESKTOP_KEYS = frozenset({
    "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "HOME", "LANG", "LANGUAGE", "PATH",
    "XDG_CACHE_HOME", "XDG_CONFIG_DIRS", "XDG_CONFIG_HOME", "XDG_CURRENT_DESKTOP",
    "XDG_DATA_DIRS", "XDG_DATA_HOME",
})
_DISPLAY_KEYS = frozenset({"DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY"})
_LOCAL_X_DISPLAY = re.compile(r"(?:unix/?)?:(?P<number>[0-9]+)(?:\.[0-9]+)?")
_XDG_PRINT_ID = re.compile(rb"(?m)(?:^|[ \t|])(?:['\"])?--print-id(?:['\"])?[ \t]*[)|]")
_TERMINAL_ID = re.compile(rb"[^:\s]+\.desktop(?::\S+)?")


@dataclass(frozen=True)
class Terminal:
    runner: str
    env_program: str
    terminal_argv: tuple[str, ...]
    manager_transport: dict[str, str]
    environment: dict[str, str]

    def start(self, entry: tuple[str, str, str], deadline: float) -> str:
        assignments = (f"{key}={value}" for key, value in self.environment.items())
        command_args = ("-i", "--", *assignments, *self.terminal_argv, *entry)
        # systemd expands dollars in ExecStart arguments, even with separate argv.
        literal_args = (arg.replace("$", "$$") for arg in command_args)
        argv = (self.runner, "--user", "--collect", "--service-type=exec",
                f"--unit=aiteam-terminal-{entry[-1]}", "--", self.env_program, *literal_args)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "unavailable"
        try:
            result = subprocess.run(
                argv, env=self.manager_transport, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=remaining, check=False,
            )
        except (FileNotFoundError, PermissionError):
            return "unavailable"
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        # Only the manager client is waited on. The unit and window run independently.
        return "sent" if result.returncode == 0 else "unknown"


def _desktop_environment(source: Iterable[tuple[str, str]]) -> dict[str, str]:
    env = {key: value for key, value in source if key in _DESKTOP_KEYS or key.startswith("LC_")}
    address = env.get("DBUS_SESSION_BUS_ADDRESS")
    if address and not all(part.startswith("unix:") for part in address.split(";")):
        env.pop("DBUS_SESSION_BUS_ADDRESS")
    return env


def _which(name: str, search: str) -> str | None:
    if not search:
        return None
    path = shutil.which(name, path=search)
    return path if path and os.path.isabs(path) else None


def _query(argv: tuple[str, ...], env: dict[str, str], deadline: float) -> bytes | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        result = subprocess.run(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=min(remaining, 3), check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _manager_environment(busctl: str, env: dict[str, str], deadline: float) -> dict[str, str] | None:
    output = _query((busctl, *_MANAGER_QUERY), env, deadline)
    if output is None:
        return None
    try:
        reply = json.loads(output)
        if not isinstance(reply, dict) or reply.get("type") != "as":
            return None
        data = reply.get("data")
        if not isinstance(data, list) or any(not isinstance(item, str) or "=" not in item for item in data):
            return None
        pairs = (item.split("=", 1) for item in data)
        return _desktop_environment((key, value) for key, value in pairs)
    except (UnicodeError, ValueError):
        return None


def _x11_available(env: dict[str, str], deadline: float) -> bool:
    match = _LOCAL_X_DISPLAY.fullmatch(env.get("DISPLAY", ""))
    if match is None:
        return False
    xdpyinfo = _which("xdpyinfo", env["PATH"])
    return xdpyinfo is not None and _query((xdpyinfo,), env, deadline) is not None


def _wayland_location(env: dict[str, str]) -> bool:
    name = env.get("WAYLAND_DISPLAY")
    if not name:
        return False
    path = Path(name)
    if path.is_absolute():
        return True

    runtime = Path(env.get("XDG_RUNTIME_DIR", ""))
    if not runtime.is_absolute() or path.name != name or name in {".", ".."}:
        return False
    try:
        folder = runtime.stat()
    except OSError:
        return False
    return stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.getuid() and stat.S_IMODE(folder.st_mode) == 0o700


def _wayland_available(env: dict[str, str], deadline: float) -> bool:
    if not _wayland_location(env):
        return False
    wayland_info = _which("wayland-info", env["PATH"])
    return wayland_info is not None and _query((wayland_info,), env, deadline) is not None


def _graphical_environment(
    preferred: dict[str, str], fallback: dict[str, str], path: str, deadline: float,
) -> dict[str, str] | None:
    # A display, its authorization, and its session bus must come from the
    # same environment when that environment supplies them.
    env = {key: value for key, value in fallback.items() if key not in _DISPLAY_KEYS}
    env.update(preferred)
    env["PATH"] = path
    x11 = _x11_available(env, deadline)
    wayland = _wayland_available(env, deadline)
    if not (x11 or wayland):
        return None
    if not x11:
        env.pop("DISPLAY", None)
        env.pop("XAUTHORITY", None)
    if not wayland:
        env.pop("WAYLAND_DISPLAY", None)
    return env


def _xdg_has_default(program: str, env: dict[str, str], deadline: float) -> bool:
    # Older implementations may interpret an unknown option as the program to
    # open. Check for the script's explicit dispatch arm before calling it.
    try:
        with open(program, "rb") as source:
            script = source.read(256 * 1024)
        if not script.startswith(b"#!") or not _XDG_PRINT_ID.search(script):
            return False
        with tempfile.TemporaryDirectory(prefix="aiteam-terminal-") as cache:
            output = _query((program, "--print-id"), {**env, "XDG_CACHE_HOME": cache}, deadline)
    except OSError:
        return False
    return output is not None and bool(_TERMINAL_ID.fullmatch(output.strip()))


def prepare(deadline: float) -> Terminal | None:
    api_env = _desktop_environment(os.environ.items())
    api_env["PATH"] = executables.search_path()
    busctl = _which("busctl", api_env["PATH"])
    runner = _which("systemd-run", api_env["PATH"])
    env_program = _which("env", api_env["PATH"])
    if not (busctl and runner and env_program):
        return None
    manager = _manager_environment(busctl, api_env, deadline)
    if manager is None:
        return None

    path = os.pathsep.join(dict.fromkeys(
        directory for paths in (manager.get("PATH", ""), api_env["PATH"])
        for directory in paths.split(os.pathsep) if os.path.isabs(directory)
    ))
    env = _graphical_environment(manager, api_env, path, deadline)
    if env is None:
        env = _graphical_environment(api_env, manager, path, deadline)
    if env is None:
        return None
    for name, arguments in _TERMINALS:
        if name == "xterm" and "DISPLAY" not in env:
            continue
        program = _which(name, path)
        if not program or (name == "xdg-terminal-exec" and not _xdg_has_default(program, env, deadline)):
            continue
        return Terminal(runner, env_program, (program, *arguments), api_env, env)
    return None
