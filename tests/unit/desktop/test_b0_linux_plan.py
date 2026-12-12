from pathlib import Path

from desktop.probes.linux.launch_plan import Graphics, plan_terminal

LAUNCH_ID = "40708023-5d3e-49b0-899b-50dbe15153e0"
STUB = Path("/probe/目录 with spaces/it's the stub")


def test_desktop_default_precedes_installed_alternative():
    names = {
        "xdg-terminal-exec": "/usr/bin/xdg-terminal-exec",
        "x-terminal-emulator": "/usr/bin/x-terminal-emulator",
    }
    display = Graphics({"DISPLAY": ":3"}, x11=True)
    plan = plan_terminal(
        LAUNCH_ID,
        stub=STUB,
        api_graphics=display,
        manager_graphics=None,
        managed_api=False,
        find_terminal=names.get,
        default_terminal_id=lambda path, env: "org.example.Terminal.desktop",
    )

    assert plan.mode == "direct"
    assert plan.argv == ("/usr/bin/xdg-terminal-exec", "--", str(STUB), "open-session", LAUNCH_ID)
    assert plan.environment == {"DISPLAY": ":3"}
