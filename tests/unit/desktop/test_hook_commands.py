import os
from pathlib import PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from aiteam.hooks import hook_versions


def test_windows_registration_round_trips_literal_arguments(monkeypatch):
    program = r"C:\程序文件\AI Team OS\aiteam-host.exe"
    script = r"C:\用户\配置 甲\hooks\ai-team-os\send_event.py"
    args = [program, "hook", "cc", script, "SessionStart", "", '中"文', "空 格\\"]

    command = hook_versions.command_line(args, windows=True)

    assert command.startswith(f'"{program}" hook cc "{script}" ')
    assert hook_versions.command_args(command, windows=True) == args
    assert hook_versions.hook_script(command, "ai-team-os", windows=True) == "send_event.py"
    monkeypatch.setattr(hook_versions, "os", SimpleNamespace(name="nt"))
    assert hook_versions.cc_command_line(args[:3], PureWindowsPath(script), args[4:]) == command


def test_posix_registration_quotes_literal_arguments_and_preserves_legacy_recognition():
    args = ["/Program Files/aiteam-host", "hook", "cc", "/配置 '甲'/hooks/ai-team-os/send_event.py",
            '"引号"', "$HOME", "", "with spaces", "\\"]
    command = hook_versions.command_line(args, windows=False)

    assert hook_versions.command_args(command, windows=False) == args
    assert hook_versions.hook_script(command, "ai-team-os", windows=False) == "send_event.py"
    legacy = '"/Python Files/python3.12" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/send_event.py" Stop'
    assert hook_versions.hook_script(legacy, "ai-team-os", windows=False) == "send_event.py"
    assert hook_versions.hook_script('python3 -m aiteam.hooks.send_event Stop', "ai-team-os") == "send_event.py"


def test_package_recognition_reads_only_the_script_position():
    program = "/Program Files/aiteam-host"
    other = "/profiles/other.py"
    chain = "/profiles/hooks/ai-team-os/send_event.py"

    for args in ([program, "hook", "cc", other, chain], [program, "dashboard", chain],
                 [program, "hook", "other", chain], ["aiteam-host", "hook", "cc", chain]):
        assert hook_versions.hook_script(hook_versions.command_line(args, windows=False), "ai-team-os",
                                         windows=False) is None


@pytest.mark.skipif(os.name != "posix", reason="uses Claude Code's POSIX shell expression")
def test_package_recognition_matches_the_claude_shell_expression_only_in_the_cc_entry():
    prefix = ["/Program Files/桌面 '甲'/aiteam-host", "hook", "cc"]
    path = PurePosixPath("/old/profile/hooks/ai-team-os/send_event.py")
    arguments = ["SessionStart", "$HOME", "", '含"引号']
    command = hook_versions.cc_command_line(prefix, path, arguments)
    parsed = hook_versions.command_args(command)

    assert parsed == [*prefix, "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/send_event.py", *arguments]
    assert hook_versions.chain_script(command, "ai-team-os") == "send_event.py"
    assert hook_versions.hook_script(command, "ai-team-os-observer") is None
    for other in (hook_versions.command_line(parsed), command.replace(" hook cc ", " hook codex "),
                  command.replace("CLAUDE_CONFIG_DIR", "OTHER_CONFIG"), command + " && ignored"):
        assert hook_versions.hook_script(other, "ai-team-os") is None


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
def test_invalid_command_lines_are_rejected(windows):
    for args in ([], [""], ["program", "arg\0"]):
        with pytest.raises(ValueError):
            hook_versions.command_line(args, windows=windows)
    for command in ("", '"" arg', 'program "unterminated', "program arg\0"):
        with pytest.raises(ValueError):
            hook_versions.command_args(command, windows=windows)
