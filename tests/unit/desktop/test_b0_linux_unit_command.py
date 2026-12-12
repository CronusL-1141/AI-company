from pathlib import Path

from desktop.probes.linux.launch_plan import Graphics, plan_terminal, transient_command


def test_transient_user_unit_has_its_own_environment_and_literal_arguments():
    launch_id = "40708023-5d3e-49b0-899b-50dbe15153e0"
    plan = plan_terminal(
        launch_id,
        stub=Path("/probe/${HOME} 目录/it's the stub"),
        api_graphics=Graphics({}),
        manager_graphics=Graphics({
            "DISPLAY": ":7",
            "XAUTHORITY": "/probe/${HOME} token",
            "AITEAM_B0_TEST_IDENTITY": "manager-stub",
        }, x11=True),
        managed_api=True,
        find_terminal={"konsole": "/usr/bin/konsole"}.get,
        default_terminal_id=lambda *_: None,
    )

    assert transient_command(plan, unit_name=f"aiteam-b0-terminal-{launch_id}") == (
        "systemd-run", "--user", "--collect", "--service-type=exec",
        "--unit=aiteam-b0-terminal-40708023-5d3e-49b0-899b-50dbe15153e0", "--",
        "/usr/bin/env", "-i", "--", "DISPLAY=:7",
        "XAUTHORITY=/probe/$${HOME} token",
        "/usr/bin/konsole", "--separate", "-e",
        "/probe/$${HOME} 目录/it's the stub", "open-session", launch_id,
    )
