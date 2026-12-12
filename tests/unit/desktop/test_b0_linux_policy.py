import shlex
from pathlib import Path

import pytest

from desktop.probes.linux.launch_plan import Graphics, plan_terminal

LAUNCH_ID = "40708023-5d3e-49b0-899b-50dbe15153e0"
STUB = Path("/probe/目录 with spaces/it's the stub")
EXPECTED = (
    ("xdg-terminal-exec", "--"),
    ("x-terminal-emulator", "-e"),
    ("gnome-terminal", "--window", "--"),
    ("konsole", "--separate", "-e"),
    ("xfce4-terminal", "--window", "--execute"),
    ("ptyxis", "--new-window", "--"),
    ("xterm", "-e"),
)


@pytest.mark.parametrize("index", range(len(EXPECTED)), ids=[entry[0] for entry in EXPECTED])
def test_terminal_order_and_fixed_arguments(index):
    installed = {item[0]: f"/usr/bin/{item[0]}" for item in EXPECTED[index:]}
    name, *flags = EXPECTED[index]
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=Graphics({"DISPLAY": ":3"}, x11=True),
        manager_graphics=None,
        managed_api=False,
        find_terminal=installed.get,
        default_terminal_id=lambda *_: "probe.desktop",
    )

    assert plan.reason == name
    assert plan.argv == (f"/usr/bin/{name}", *flags, str(STUB), "open-session", LAUNCH_ID)


def test_default_selector_without_entry_falls_back_before_launch():
    installed = {
        "xdg-terminal-exec": "/usr/bin/xdg-terminal-exec",
        "x-terminal-emulator": "/usr/bin/x-terminal-emulator",
    }
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=Graphics({"DISPLAY": ":3"}, x11=True),
        manager_graphics=None,
        managed_api=False,
        find_terminal=installed.get,
        default_terminal_id=lambda *_: None,
    )

    assert plan.reason == "x-terminal-emulator"


def unexpected_probe(*_):
    pytest.fail("a terminal was probed before the prerequisites were met")


@pytest.mark.parametrize(
    ("managed_api", "api", "manager", "reason"),
    [
        (True, Graphics({"DISPLAY": ":3"}, x11=True), None, "no-user-manager"),
        (True, Graphics({"DISPLAY": ":3"}), Graphics({"WAYLAND_DISPLAY": "gone"}), "no-graphics"),
    ],
    ids=["managed-no-manager", "stale-display-variables"],
)
def test_manual_precedes_terminal_probe_without_launch_prerequisites(managed_api, api, manager, reason):
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=api,
        manager_graphics=manager,
        managed_api=managed_api,
        find_terminal=unexpected_probe,
        default_terminal_id=unexpected_probe,
    )

    assert plan.mode == "manual"
    assert plan.reason == reason
    assert plan.argv == ()
    assert plan.environment == {}
    assert plan.manual_command is not None
    assert shlex.split(plan.manual_command) == [str(STUB), "open-session", LAUNCH_ID]
    assert len(plan.manual_command.splitlines()) == 1


def test_wayland_does_not_make_direct_xterm_eligible():
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=Graphics({"WAYLAND_DISPLAY": "/probe/wayland-0"}, wayland=True),
        manager_graphics=None,
        managed_api=False,
        find_terminal={"xterm": "/usr/bin/xterm"}.get,
        default_terminal_id=unexpected_probe,
    )

    assert plan.mode == "manual"
    assert plan.reason == "no-terminal"


def test_managed_api_rechecks_graphics_and_prefers_user_manager():
    sources = {
        "stub": STUB,
        "api_graphics": Graphics({"WAYLAND_DISPLAY": "startup-socket"}),
        "managed_api": True,
        "find_terminal": {"ptyxis": "/usr/bin/ptyxis"}.get,
        "default_terminal_id": unexpected_probe,
    }
    early = plan_terminal(LAUNCH_ID, manager_graphics=Graphics({}), **sources)
    late = plan_terminal(
        LAUNCH_ID,
        manager_graphics=Graphics({"WAYLAND_DISPLAY": "/probe/logged-in"}, wayland=True),
        **sources,
    )

    assert (early.mode, early.reason) == ("manual", "no-graphics")
    assert (late.mode, late.reason) == ("user-unit", "ptyxis")
    assert late.environment == {"WAYLAND_DISPLAY": "/probe/logged-in"}


def test_api_graphics_can_fill_in_for_headless_user_manager():
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=Graphics({
            "DISPLAY": ":3",
            "WAYLAND_DISPLAY": "stale",
            "LC_CTYPE": "C.UTF-8",
            "AITEAM_B0_TEST_IDENTITY": "api-stub",
        }, x11=True),
        manager_graphics=Graphics({}),
        managed_api=True,
        find_terminal={"xterm": "/usr/bin/xterm"}.get,
        default_terminal_id=unexpected_probe,
    )

    assert (plan.mode, plan.reason) == ("user-unit", "xterm")
    assert plan.environment == {"DISPLAY": ":3", "LC_CTYPE": "C.UTF-8"}
