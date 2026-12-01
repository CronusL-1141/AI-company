"""scripts/uninstall.py removes the OS's own files and leaves the user's (docs/atomic-install-design.md §3.7, S5).

The real installer installs one config folder of a throwaway HOME (``install_box``);
the user then links one OS command to a file of their own, puts a note of their own
into an OS skill's folder and registers a hook of another tool; the real uninstaller
runs as its own process. It used to delete the link by name and the whole skill
folder with the note in it, and to delete the hook chain before withdrawing its
registration (a session in between ran commands whose files were gone; with a
settings.json it could not read, the registration stayed for good). Now it deletes
only files holding bytes the OS shipped, names what it leaves, and removes the chain
only once nothing registers it.

Two steps of the uninstaller reach outside the box and are made inert: stopping the
API (AITEAM_API_URL names another host, so there is no local API to stop) and
``pip uninstall`` (the uninstaller runs with ``sys.executable`` set to a stand-in
that answers every call with exit 1, so the package probe finds nothing and no real
interpreter ever removes a package).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell stand-in and links")

OTHER_TOOL = "/opt/other-tool/notify --stop"
# Runs the uninstaller as `python3 scripts/uninstall.py ...` would, with sys.executable replaced.
RUNNER = ("import runpy, sys\n"
          "sys.executable = sys.argv[1]\n"
          "sys.argv = sys.argv[2:]\n"
          "runpy.run_path(sys.argv[0], run_name='__main__')\n")


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@pytest.fixture()
def installed(box: Box) -> Path:
    """One config folder after a real install, plus a hook of another tool in its settings.json."""
    config = box.config("cfg")
    result = box.install_into(config)
    assert result.returncode == 0, result.stdout + result.stderr
    settings = box.settings(config)
    settings["hooks"].setdefault("Stop", []).append({"hooks": [{"type": "command", "command": OTHER_TOOL}]})
    (config / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return config


def _uninstall(box: Box, config: Path):
    """``scripts/uninstall.py --config-dir <config>`` as its own process, stdin empty; (result, stand-in calls)."""
    log = box.tmp / "python-stand-in.log"
    stand_in = box.tmp / "python-stand-in"
    stand_in.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log}'\nexit 1\n", encoding="utf-8")
    stand_in.chmod(0o755)
    runner = box.tmp / "run_uninstall.py"
    runner.write_text(RUNNER, encoding="utf-8")
    result = box.run([sys.executable, str(runner), str(stand_in), str(ROOT / "scripts" / "uninstall.py"),
                      "--config-dir", str(config)], AITEAM_API_URL="http://os-api.invalid:8000")
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def _harmless(result, calls: list[str]) -> None:
    out = result.stdout
    assert "AITEAM_API_URL points to another host" in out, out
    assert "ai-team-os is not installed for" in out, out
    assert len(calls) == 1 and calls[0].startswith("-c "), calls  # the package probe only, never pip


def test_uninstall_keeps_the_users_link_and_files_and_removes_the_rest(box: Box, installed: Path) -> None:
    config = installed
    mine = box.tmp / "dotfiles" / "os-help.md"
    mine.parent.mkdir()
    mine.write_bytes(b"my own help\n")
    command = config / "commands" / "os-help.md"
    command.unlink()
    command.symlink_to(mine)
    note = config / "skills" / "os-workflow" / "my-notes.md"
    note.write_bytes(b"my notes\n")
    chain = config / "hooks" / "ai-team-os"
    assert (chain / "versions").is_dir() and (chain / "CURRENT").is_file(), "installed as version folders"

    result, calls = _uninstall(box, config)

    out = result.stdout
    assert result.returncode == 0, out + result.stderr
    _harmless(result, calls)
    assert command.is_symlink() and os.readlink(command) == str(mine)
    assert mine.read_bytes() == b"my own help\n"
    assert str(command) in out
    assert note.read_bytes() == b"my notes\n"
    assert str(note) in out
    assert sorted(path.name for path in note.parent.iterdir()) == ["my-notes.md"], "the OS's skill files go"
    assert not (config / "skills" / "meeting-facilitate").exists(), "a skill folder left empty goes"
    assert not (config / "commands" / "os-status.md").exists()
    assert not (config / "loop.md").exists()
    assert not chain.exists(), "versions, CURRENT, the owner record and every stub are gone"
    assert box.registered(config) == [("Stop", OTHER_TOOL)]
    assert "ai-team-os" not in json.loads((config / ".claude.json").read_text(encoding="utf-8")).get("mcpServers", {})


def test_a_settings_json_it_cannot_read_keeps_the_chain_and_fails_the_uninstall(box: Box, installed: Path) -> None:
    """W6: the chain's files go only after the registration is withdrawn; here it cannot be."""
    config = installed
    broken = (config / "settings.json").read_bytes().rstrip()[:-1] + b",}\n"  # a trailing comma
    (config / "settings.json").write_bytes(broken)
    chain = config / "hooks" / "ai-team-os"
    stubs = sorted(path.name for path in chain.glob("*.py"))
    assert stubs, "installed with entry stubs"

    result, calls = _uninstall(box, config)

    out = result.stdout
    assert result.returncode == 1, out + result.stderr
    _harmless(result, calls)
    assert (config / "settings.json").read_bytes() == broken
    assert str(config / "settings.json") in out
    assert sorted(path.name for path in chain.glob("*.py")) == stubs, "every registered command still finds its file"
    assert (chain / "CURRENT").is_file() and (chain / "versions").is_dir()
