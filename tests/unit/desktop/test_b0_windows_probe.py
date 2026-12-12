from pathlib import PureWindowsPath

import pytest

from desktop.probes.windows.probe import LaunchResult, ProcessNotCreatedError, launch


def test_wt_receives_only_the_fixed_program_and_launch_id():
    installation = PureWindowsPath(r"C:\安装 中文\工具 箱")
    wt = PureWindowsPath(r"C:\终端 工具\wt.exe")
    calls = []

    result = launch(installation, wt, interactive=True, qualified={"wt", "console"},
                    start=lambda argv, flags: calls.append((argv, flags)))

    assert result == LaunchResult("accepted", "wt")
    assert calls == [([
        str(wt), "-w", "new", "new-tab", str(installation / "b0-host.exe"),
        "open-session", "8197d536-4b4d-48a1-977c-6cc605be1184",
    ], 0)]


@pytest.mark.parametrize("missing_wt", [True, False], ids=["absent", "create-failed"])
def test_new_console_is_used_when_wt_cannot_start(missing_wt):
    installation = PureWindowsPath(r"C:\安装 中文")
    wt = PureWindowsPath(r"C:\终端\wt.exe")
    calls = []

    def start(argv, flags):
        calls.append((argv, flags))
        if argv[0] == str(wt):
            raise ProcessNotCreatedError("fixture executable missing")

    result = launch(installation, None if missing_wt else wt, interactive=True,
                    qualified={"wt", "console"}, start=start)

    assert result == LaunchResult("accepted", "console")
    assert len(calls) == (1 if missing_wt else 2)
    assert calls[-1] == ([r"C:\安装 中文\b0-host.exe", "open-session", "8197d536-4b4d-48a1-977c-6cc605be1184"], 0x10)


def test_unknown_wt_failure_does_not_create_another_console_or_offer_a_manual_command():
    calls = []

    def start(argv, _flags):
        calls.append(argv[0])
        raise TimeoutError("the fixture did not report completion")

    result = launch(PureWindowsPath(r"C:\安装 中文"), PureWindowsPath(r"C:\终端\wt.exe"),
                    interactive=True, qualified={"wt", "console"}, start=start)

    assert (result.status, result.method, result.command) == ("unknown", "wt", None)
    assert calls == [r"C:\终端\wt.exe"]


@pytest.mark.parametrize("interactive, qualified, expected_attempts", [
    pytest.param(False, {"wt", "console"}, [], id="non-interactive"),
    pytest.param(True, set(), [], id="unverified-lifetime"),
    pytest.param(True, {"wt", "console"}, [r"C:\终端\wt.exe", r"C:\O'Neil 应用\b0-host.exe"], id="creation-failed"),
])
def test_manual_uses_one_quoted_powershell_line_and_the_same_id(interactive, qualified, expected_attempts):
    calls = []

    def start(argv, _flags):
        calls.append(argv[0])
        raise ProcessNotCreatedError("fixture executable missing")

    result = launch(PureWindowsPath(r"C:\O'Neil 应用"), PureWindowsPath(r"C:\终端\wt.exe"),
                    interactive=interactive, qualified=qualified, start=start)

    assert result.status == "manual"
    assert result.command == "& 'C:\\O''Neil 应用\\b0-cli.exe' launch --manual 8197d536-4b4d-48a1-977c-6cc605be1184"
    assert calls == expected_attempts
