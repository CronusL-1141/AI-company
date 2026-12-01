"""Rules of docs/atomic-install-design.md the reviews of task a5d5709a found broken, in real processes.

* A fixed-path asset whose folder is a file of the user's cannot be reached: it is
  ``unknown``, named, and the update goes on (the update died on NotADirectoryError).
* A global config file that cannot be read is left byte for byte, and the project-level
  ``.mcp.json`` fallback lands in the checkout the installer runs from: the box's copy,
  never this tree.
* A registration file whose part the OS merges into has another shape is left byte for
  byte, without a traceback: ``mcpServers`` of the global config is one WARN and the
  install goes on (as before version folders); ``hooks`` of settings.json is one [FAIL]
  naming the file and the key, and the install ends incomplete (exit 1).
* The uninstaller reads settings.json once its wait for sessions to reload is over
  (§3.5 lifetime rule 3): an update that registers the chain again during that wait
  keeps every file it registered (they used to be removed: each later hook call exit 2),
  and the uninstall ends incomplete (exit 1).

Every installer, updater and hook is its own process inside a throwaway HOME
(``install_box``), run from the box's copy of this tree; the interleaving is forced
in the process under test, never with sleeps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands and links")

CHAIN = Path("hooks") / "ai-team-os"
# Runs a script as `python3 <script> ...` would; at the first time.sleep of hook_versions.remove (which then does
# not sleep) it runs the command after --then to completion before going on. The log: its exit code, its output.
INTERLEAVE = """
import runpy, subprocess, sys, time
log, script = sys.argv[1], sys.argv[2]
cut = sys.argv.index("--then")
own, other = sys.argv[3:cut], sys.argv[cut + 1:]
state = {"done": False}
def sleep(seconds, real=time.sleep):
    if state["done"] or sys._getframe(1).f_code.co_name != "remove":
        return real(seconds)
    state["done"] = True
    done = subprocess.run(other, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    with open(log, "w") as stream:
        stream.write(f"{done.returncode}\\n{done.stdout}{done.stderr}")
time.sleep = sleep
if len(own) > 1 and own[0] == "--executable":  # the uninstaller runs with a stand-in for sys.executable
    sys.executable, own = own[1], own[2:]
sys.argv = [script, *own]
runpy.run_path(script, run_name="__main__")
"""


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _ok(result: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    return result


def _fire_all(box: Box, config: Path) -> list[tuple[str, int, str]]:
    """Every registered command run once as Claude Code runs it: (command, exit code, stderr tail)."""
    results = []
    for event, command in sorted(set(box.registered(config))):
        done = box.fire(command, event, config)
        results.append((command, done.returncode, done.stderr[-300:]))
    return results


def test_an_asset_whose_folder_is_a_users_file_is_named_and_the_update_goes_on(box: Box) -> None:
    """A level above a skill file is a file: unknown (named, nothing written), and loop.md still lands after it."""
    config = box.config("cfg")
    (config / "skills").mkdir()
    note = config / "skills" / "os-workflow"
    note.write_bytes(b"my notes where a skill folder goes\n")

    result = _ok(box.install_into(config))

    assert note.read_bytes() == b"my notes where a skill folder goes\n"
    assert f"{note}{os.sep}" in result.stdout
    assert (config / "loop.md").read_bytes() == (ROOT / "plugin" / "loop.md").read_bytes()
    assert (config / "commands" / "os-help.md").is_file()


def test_an_unreadable_global_config_is_left_byte_for_byte_and_the_fallback_stays_in_the_box(box: Box) -> None:
    config = box.config("cfg")
    mine = b'{"theme": "dark",}'
    (config / ".claude.json").write_bytes(mine)

    box.install_into(config)

    assert (config / ".claude.json").read_bytes() == mine
    # The project-level fallback goes into the checkout the installer runs from: the box's copy, never this tree.
    fallback = json.loads((box.checkout / ".mcp.json").read_text(encoding="utf-8"))
    assert fallback["mcpServers"]["ai-team-os"]["cwd"] == str(box.checkout)


def test_a_global_config_whose_mcp_servers_is_not_an_object_is_one_warning_and_the_install_goes_on(box: Box) -> None:
    config = box.config("cfg")
    mine = json.dumps({"mcpServers": ["my", "list"], "theme": "dark"}).encode()
    (config / ".claude.json").write_bytes(mine)

    result = _ok(box.install_into(config))

    assert (config / ".claude.json").read_bytes() == mine
    assert f'[WARN] Could not register global MCP: {config / ".claude.json"}: its "mcpServers"' in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    assert box.registered(config)


def test_a_settings_json_whose_hooks_is_not_an_object_is_named_and_the_install_is_incomplete(box: Box) -> None:
    config = box.config("cfg")
    mine = json.dumps({"hooks": ["not", "an", "object"], "model": "my-own"}).encode()
    (config / "settings.json").write_bytes(mine)

    result = box.install_into(config)

    assert result.returncode == 1, result.stdout[-3000:] + result.stderr[-3000:]
    assert (config / "settings.json").read_bytes() == mine
    assert f'[FAIL] Hooks not registered: {config / "settings.json"}: its "hooks"' in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_an_update_during_the_uninstallers_wait_keeps_every_file_it_registers(box: Box) -> None:
    """§3.5 lifetime rule 3: the uninstaller reads settings.json after its wait. An update run during the wait
    registers the chain again; the uninstaller then removes nothing of it, and every registered hook runs."""
    config = box.config("cfg")
    _ok(box.install_into(config))
    stand_in = box.tmp / "python-stand-in"
    stand_in.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")  # pip and the package probe find nothing
    stand_in.chmod(0o755)
    runner, log = box.tmp / "interleave.py", box.tmp / "interleaved.log"
    runner.write_text(INTERLEAVE, encoding="utf-8")
    uninstall = [str(ROOT / "scripts" / "uninstall.py"), "--executable", str(stand_in), "--config-dir", str(config)]
    update = [sys.executable, str(box.checkout / "install.py"), "--update", "--offline", "--config-dir", str(config)]

    result = box.run([sys.executable, str(runner), str(log), *uninstall, "--then", *update], config=config,
                     AITEAM_HOOK_SETTLE_SECONDS="5", AITEAM_API_URL="http://os-api.invalid:8000")

    code, output = log.read_text(encoding="utf-8").split("\n", 1)
    assert code == "0", output[-3000:]
    assert result.returncode == 1 and "Uninstall incomplete" in result.stdout, result.stdout[-3000:]
    assert f"{config / CHAIN} is still run by" in result.stdout, result.stdout[-3000:]
    assert box.registered(config) and (config / CHAIN / "CURRENT").is_file()
    assert [run for run in _fire_all(box, config) if run[1] != 0] == [], result.stdout[-3000:]
