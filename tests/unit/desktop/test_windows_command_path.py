from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest
from integration import test_packaged_desktop as packaged

from aiteam.hooks import hook_versions


class FixtureWindowsPath(PureWindowsPath):
    def resolve(self):
        return self


@pytest.mark.parametrize(
    "script_name, accepted",
    [("send_event_codex.py", True), ("other_send_event_codex.py", False)],
    ids=["mixed-separators", "different-script"],
)
def test_windows_codex_registration_runs_the_registered_script(monkeypatch, script_name, accepted):
    # Given a Windows registration with a literal slash before the filename.
    home = FixtureWindowsPath(r"C:\本机 用户")
    launcher = home / "Programs/AI Team OS/desktop/aiteam-host.exe"
    chain = home / "另一个 Codex/hooks/ai-team-os-observer"
    script = chain / "send_event_codex.py"
    command = f'"{launcher}" hook codex "{chain}/{script_name}" PreToolUse'
    document = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
    program = packaged.Program.__new__(packaged.Program)
    program.home = home
    program.root = launcher.parent
    program.work = home / "工作 目录"
    program.env = {}
    program.prefix = []
    windows = SimpleNamespace(name="nt")
    monkeypatch.setattr(packaged, "os", windows)
    monkeypatch.setattr(hook_versions, "os", windows)
    monkeypatch.setattr(packaged.layout, "executable", lambda root, name: root / f"{name}.exe")
    calls = []
    receipt = object()

    def record(argv, **kwargs):
        calls.append((argv, kwargs["input"]))
        return receipt

    monkeypatch.setattr(packaged, "subprocess", SimpleNamespace(run=record))
    payload = '{"tool_name":"update_plan"}'

    # When the package smoke test starts the registered Hook.
    if accepted:
        # Then it must pass the registered argv unchanged, with the payload.
        assert program.registered_hook("codex", document, script, "PreToolUse", payload) == (command, receipt)
        assert calls == [([str(launcher), "hook", "codex", f"{chain}/{script_name}", "PreToolUse"], payload)]
    else:
        # Then a different script with a similar name must never be started.
        with pytest.raises(AssertionError):
            program.registered_hook("codex", document, script, "PreToolUse", payload)
        assert not calls
