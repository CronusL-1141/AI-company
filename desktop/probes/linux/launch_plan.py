"""Pure launch planning for the isolated Linux desktop probe."""

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import UUID

TERMINALS = (
    ("xdg-terminal-exec", ("--",)),
    ("x-terminal-emulator", ("-e",)),
    ("gnome-terminal", ("--window", "--")),
    ("konsole", ("--separate", "-e")),
    ("xfce4-terminal", ("--window", "--execute")),
    ("ptyxis", ("--new-window", "--")),
    ("xterm", ("-e",)),
)
GRAPHICS_KEYS = {"DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"}
DESKTOP_KEYS = {
    "DBUS_SESSION_BUS_ADDRESS",
    "HOME",
    "LANG",
    "LANGUAGE",
    "PATH",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_DIRS",
    "XDG_CONFIG_HOME",
    "XDG_CURRENT_DESKTOP",
    "XDG_DATA_DIRS",
    "XDG_DATA_HOME",
}


@dataclass(frozen=True)
class Graphics:
    environment: Mapping[str, str]
    x11: bool = False
    wayland: bool = False

    def launch_environment(self) -> dict[str, str]:
        keys = DESKTOP_KEYS | GRAPHICS_KEYS
        if not self.x11:
            keys -= {"DISPLAY", "XAUTHORITY"}
        if not self.wayland:
            keys -= {"WAYLAND_DISPLAY"}
        return {
            key: value
            for key, value in self.environment.items()
            if key in keys or key.startswith("LC_")
        }


@dataclass(frozen=True)
class LaunchPlan:
    mode: Literal["direct", "user-unit", "manual"]
    reason: str
    argv: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    manual_command: str | None = None


def stub_arguments(stub: Path, launch_id: str) -> tuple[str, str, str]:
    if not stub.is_absolute() or str(UUID(launch_id)) != launch_id:
        raise ValueError("expected an absolute probe path and a canonical UUID")
    return (str(stub), "open-session", launch_id)


def plan_terminal(
    launch_id: str,
    *,
    stub: Path,
    api_graphics: Graphics,
    manager_graphics: Graphics | None,
    managed_api: bool,
    find_terminal: Callable[[str], str | None],
    default_terminal_id: Callable[[str, Mapping[str, str]], str | None],
) -> LaunchPlan:
    stub_argv = stub_arguments(stub, launch_id)
    if managed_api and manager_graphics is None:
        return LaunchPlan("manual", "no-user-manager", manual_command=shlex.join(stub_argv))

    graphics = api_graphics
    if manager_graphics is not None and (manager_graphics.x11 or manager_graphics.wayland):
        graphics = manager_graphics
    if not (graphics.x11 or graphics.wayland):
        return LaunchPlan("manual", "no-graphics", manual_command=shlex.join(stub_argv))

    environment = graphics.launch_environment()
    for name, terminal_args in TERMINALS:
        if name == "xterm" and not graphics.x11:
            continue
        executable = find_terminal(name)
        if not executable or not Path(executable).is_absolute():
            continue
        if name == "xdg-terminal-exec" and not default_terminal_id(executable, environment):
            continue
        mode = "direct" if manager_graphics is None else "user-unit"
        return LaunchPlan(mode, name, (executable, *terminal_args, *stub_argv), environment)

    return LaunchPlan("manual", "no-terminal", manual_command=shlex.join(stub_argv))


def transient_command(plan: LaunchPlan, *, unit_name: str) -> tuple[str, ...]:
    """Describe the temporary user service without creating it."""
    if plan.mode != "user-unit":
        raise ValueError("the plan has no user unit")
    assignments = (f"{key}={value}" for key, value in plan.environment.items())
    command = ("/usr/bin/env", "-i", "--", *assignments, *plan.argv)
    # systemd 249 expands dollars even when systemd-run receives separate argv.
    literal_command = (argument.replace("$", "$$") for argument in command)
    return (
        "systemd-run",
        "--user",
        "--collect",
        "--service-type=exec",
        f"--unit={unit_name}",
        "--",
        *literal_command,
    )
