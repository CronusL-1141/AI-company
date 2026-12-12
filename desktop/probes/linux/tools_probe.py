"""Inspect an existing disposable Linux desktop from its own login session."""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from .launch_plan import Graphics, plan_terminal

MANAGER_ENVIRONMENT = (
    "busctl", "--user", "--json=short", "get-property",
    "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
    "org.freedesktop.systemd1.Manager", "Environment",
)
LOCAL_X_DISPLAY = re.compile(r"(?:unix/?)?:[0-9]+(?:\.[0-9]+)?")
STUB = Path(__file__).with_name("open_session_stub.py").absolute()


def probe_command(argv: tuple[str, ...], env: Mapping[str, str]) -> str | None:
    try:
        result = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def manager_environment(env: Mapping[str, str]) -> dict[str, str] | None:
    if not shutil.which("systemd-run", path=env.get("PATH", os.defpath)):
        return None
    output = probe_command(MANAGER_ENVIRONMENT, env)
    if output is None:
        return None
    result = json.loads(output)
    if result["type"] != "as":
        raise ValueError("expected a systemd manager environment string array")
    allowed = Graphics(dict(value.split("=", 1) for value in result["data"]), True, True)
    return allowed.launch_environment()


def has_wayland_socket(env: Mapping[str, str]) -> bool:
    name = env.get("WAYLAND_DISPLAY")
    if not name:
        return False
    socket_path = Path(name)
    if not socket_path.is_absolute():
        runtime = Path(env.get("XDG_RUNTIME_DIR", ""))
        if not runtime.is_absolute() or socket_path.name != name:
            return False
        try:
            runtime_stat = runtime.stat()
        except OSError:
            return False
        if runtime_stat.st_uid != os.getuid() or stat.S_IMODE(runtime_stat.st_mode) != 0o700:
            return False
        socket_path = runtime / socket_path
    return socket_path.is_socket()


def inspect_graphics(env: Mapping[str, str]) -> Graphics:
    filtered = Graphics(env, x11=True, wayland=True).launch_environment()
    x11 = bool(
        LOCAL_X_DISPLAY.fullmatch(filtered.get("DISPLAY", ""))
        and probe_command(("xdpyinfo",), filtered) is not None
    )
    wayland = bool(
        has_wayland_socket(filtered)
        and probe_command(("wayland-info",), filtered) is not None
    )
    return Graphics(filtered, x11=x11, wayland=wayland)


def inspect_default_terminal(executable: str, env: Mapping[str, str]) -> str | None:
    with tempfile.TemporaryDirectory(prefix="aiteam-b0-cache-") as cache:
        output = probe_command((executable, "--print-id"), {**env, "XDG_CACHE_HOME": cache})
    if output is not None and re.fullmatch(r"[^:\s]+\.desktop(?::\S+)?", output.strip()):
        return output.strip()
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isolated-lab", action="store_true", help="probe an existing disposable Linux login")
    parser.add_argument("--managed-api", action="store_true", help="model an API started in a user service")
    parser.add_argument("--headless-api", action="store_true", help="model an API launched before graphical login")
    parser.add_argument("--xdg-print-id", action="store_true", help="installed xdg-terminal-exec supports --print-id")
    args = parser.parse_args()
    if sys.platform != "linux" or not args.isolated_lab:
        parser.error("run only in an existing disposable Linux login with --isolated-lab")

    env = Graphics(os.environ, x11=True, wayland=True).launch_environment()
    address = env.get("DBUS_SESSION_BUS_ADDRESS", "")
    if address and not address.startswith("unix:"):
        parser.error("the isolated lab must use a local Unix session bus")
    manager_env = manager_environment(env)
    manager = None if manager_env is None else inspect_graphics(manager_env)
    api = Graphics({}) if args.headless_api else inspect_graphics(env)
    plan = plan_terminal(
        str(uuid4()),
        stub=STUB,
        api_graphics=api,
        manager_graphics=manager,
        managed_api=args.managed_api,
        find_terminal=shutil.which,
        default_terminal_id=inspect_default_terminal if args.xdg_print_id else lambda *_: None,
    )
    print(json.dumps({
        "manager_reachable": manager is not None,
        "manager_x11": manager is not None and manager.x11,
        "manager_wayland": manager is not None and manager.wayland,
        "api_x11": api.x11,
        "api_wayland": api.wayland,
        "mode": plan.mode,
        "reason": plan.reason,
        "argv": plan.argv,
        "environment_keys": sorted(plan.environment),
        "manual_command": plan.manual_command,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
