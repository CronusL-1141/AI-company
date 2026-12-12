"""The exit-race stress tool (tests/manual/tools_hook_exit_race.py) measures in a sandbox or says it did not.

* A round writes nothing outside its temp directory, whatever folders the caller's
  environment names: the hook processes get an environment built from nothing, in
  which every path but PATH is in the sandbox.
* --hook is the caller's path; a file that is not there is refused before any run.
* A run that ends with a status outside --expect voids the round (exit 2), and the
  report says what it wrote; it is never counted as a run that did not crash.

Real hook processes, a few per test, through the tool's own entry.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from ._notice_fakes import PLUGIN_HOOKS, ROOT

_spec = importlib.util.spec_from_file_location("tools_hook_exit_race", ROOT / "tests/manual/tools_hook_exit_race.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

# The variables that name a folder a hook or a library it uses may write to, as a caller's shell may set them.
_CALLER_FOLDERS = ("XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "AITEAM_DATA_DIR",
                   "AITEAM_CODEX_STATE_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME")


def _round(capsys, *argv: str) -> tuple[int, dict]:
    status = tool.main([*argv, "--jobs", "1"])
    return status, json.loads(capsys.readouterr().out)


def test_every_path_a_hook_process_gets_is_in_its_sandbox(tmp_path, monkeypatch):
    """Built from nothing: whichever variable a hook reads, a folder it names is in the sandbox (PATH aside)."""
    for name in _CALLER_FOLDERS:
        monkeypatch.setenv(name, str(tmp_path / "caller" / name))
    env, cwd = tool._sandbox(tmp_path / "box", trap=True)
    outside = {name: value for name, value in env.items()
               if name != "PATH" and os.path.isabs(value) and not Path(value).is_relative_to(tmp_path / "box")}
    assert outside == {}
    assert cwd.is_relative_to(tmp_path / "box")


def test_a_round_writes_nothing_outside_its_sandbox(tmp_path, monkeypatch, capsys):
    caller = tmp_path / "caller"
    for name in _CALLER_FOLDERS:
        (caller / name).mkdir(parents=True)
        monkeypatch.setenv(name, str(caller / name))
    monkeypatch.setenv("AITEAM_UNREAD_AUDIT_PATH", str(caller / "unread-invocations.jsonl"))
    status, report = _round(capsys, "--hook", str(PLUGIN_HOOKS / "channel_unread.py"), "--event",
                            "UserPromptSubmit", "--runs", "2")
    assert (status, report["outcomes"]) == (0, {"exit 0": 2})
    assert [path for path in caller.rglob("*") if path.is_file()] == []


def test_a_relative_hook_path_is_the_callers(monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    status, report = _round(capsys, "--hook", "plugin/hooks/workflow_reminder.py", "--runs", "1")
    assert (status, report["outcomes"]) == (0, {"exit 0": 1})
    assert report["hook"] == str(PLUGIN_HOOKS / "workflow_reminder.py")


def test_a_hook_that_is_not_there_is_refused(tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        tool.main(["--hook", str(tmp_path / "missing.py"), "--runs", "1", "--jobs", "1"])
    assert stop.value.code == 2
    assert "no file at" in capsys.readouterr().err


@pytest.mark.parametrize(("expect", "status"), [((), 2), (("--expect", "3"), 0)], ids=["voids", "expected"])
def test_a_status_outside_expect_voids_the_round(tmp_path, capsys, expect, status):
    hook = tmp_path / "refuses.py"
    hook.write_text('import sys\nsys.stderr.write("no such tool\\n")\nsys.exit(3)\n', encoding="utf-8")
    got, report = _round(capsys, "--hook", str(hook), "--runs", "2", *expect)
    assert (got, report["outcomes"], report["crashes"]) == (status, {"exit 3": 2}, 0)
    assert report["void_runs"] == (2 if status else 0)
    assert report["void_said"] == ({"exit 3": "no such tool"} if status else {})
