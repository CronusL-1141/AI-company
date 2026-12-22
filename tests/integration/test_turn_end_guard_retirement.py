"""Updating from a release that registered the turn-end guard (task 9120da71).

Release v1.18.2's own installer registers ``turn_end_guard.py`` on Stop and
UserPromptSubmit and ships the ``/os-watcher`` command. ``install.py --update
--offline`` of this tree, run in a throwaway HOME the way the user runs it (with
``CLAUDE_CONFIG_DIR`` set, ``install_box``), takes both registrations and the
command out, ships no guard in the new version, and leaves every hook and every
settings key the OS does not own exactly as it was. The guard's entry stub stays at
the chain root and runs nothing (docs/atomic-install-design.md §3.5): a session
started before the update still calls the registration it loaded.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box, archive, service_took_over

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")

RELEASE = "v1.18.2"
GUARD = "turn_end_guard.py"
CHAIN = Path("hooks") / "ai-team-os"
STUB = (ROOT / "plugin" / "hooks" / "entry_stub.py").read_bytes()
OS_HOOK = "/hooks/ai-team-os/"


def _ok(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]


def _not_owned(settings: dict) -> dict:
    """Every hook the OS does not own, in its group and event as settings.json has it."""
    kept = {}
    for event, groups in settings.get("hooks", {}).items():
        rest = []
        for group in groups:
            hooks = [hook for hook in group["hooks"] if OS_HOOK not in hook.get("command", "")]
            if hooks:
                rest.append({**group, "hooks": hooks})
        if rest:
            kept[event] = rest
    return kept


def test_update_from_a_release_with_the_guard_removes_it_and_keeps_the_rest(tmp_path: Path) -> None:
    box = Box(tmp_path)
    config = box.config("cfg")
    _ok(box.install_into(config, checkout=archive(RELEASE, box.tmp / RELEASE)))
    released = box.registered(config)
    assert {event for event, command in released if GUARD in command} == {"Stop", "UserPromptSubmit"}
    assert (config / "commands" / "os-watcher.md").is_file()

    settings = box.settings(config)
    own_stop = {"type": "command", "command": "bash ~/bin/notify-stop.sh", "timeout": 3}
    settings["hooks"]["Stop"][0]["hooks"].append(own_stop)  # beside the guard, in the OS's group
    settings["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "bash ~/bin/second.sh"}]})
    settings["hooks"]["Notification"] = [{"matcher": "", "hooks": [{"type": "command", "command": "say hi"}]}]
    settings.update({"model": "opus", "env": {"MY_FLAG": "1"}, "permissions": {"allow": ["Bash(ls:*)"]},
                     "statusLine": {"type": "command", "command": "~/bin/status.sh"}})
    (config / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
    before = box.settings(config)

    _ok(box.update(config=config))

    after = box.settings(config)
    current = box.registered(config)
    assert not any(GUARD in command for _event, command in current)
    assert {key: value for key, value in after.items() if key != "hooks"} == \
        {key: value for key, value in before.items() if key != "hooks"}
    assert _not_owned(after) == _not_owned(before)
    kept = {(event, command) for event, command in released
            if GUARD not in command and not service_took_over(event, command)}
    assert kept <= set(current)
    chain = config / CHAIN
    version = (chain / "CURRENT").read_text(encoding="utf-8").strip()
    assert not (chain / "versions" / version / GUARD).exists()
    assert (chain / GUARD).read_bytes() == STUB
    for event, command in released:
        if GUARD in command:
            fired = box.fire(command, event, config)
            assert (fired.returncode, fired.stdout) == (0, ""), fired.stderr[-2000:]
    assert not (config / "commands" / "os-watcher.md").exists()
