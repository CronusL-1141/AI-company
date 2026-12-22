"""The installer's fixed-path assets and registration file in every state (docs/atomic-install-design.md §6.1 L11, L12).

Entries: a command, a skill file and loop.md (copied by the asset ledger, D6), and
settings.json (merged by the registration rule, §3.8). Situations: the shipped bytes,
an older shipped version, the user's own bytes, missing, the file a link, its folder
a link, a dangling link, a folder of the same name, unreadable. Each runs install.py's
own function in this process with the config folder in a temporary HOME and asserts:
no exception, the user's things byte for byte as they were, the kept ones named, and
the action table's outcome (installed, refreshed, left alone).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX links and permissions")

SITUATIONS = ("shipped", "older", "users", "missing", "file-link", "folder-link", "dangling", "folder", "unreadable")
ASSETS = {"command": "commands/os-help.md", "skill": "skills/os-workflow/SKILL.md", "loop": "loop.md"}


def _older(relative: str) -> bytes:
    """An older version the OS shipped at ``relative`` (from this repository's history)."""
    source = f"plugin/{relative}"
    current = (ROOT / source).read_bytes()
    for commit in subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--", source], capture_output=True,
                                 text=True, check=True).stdout.split():
        data = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{source}"], capture_output=True).stdout
        if data and data != current:
            return data
    pytest.skip(f"no older version of {source} in this clone's history")


@pytest.fixture()
def installer(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    spec = importlib.util.spec_from_file_location("_state_matrix_installer", ROOT / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.FAILED.clear()
    return module, home / ".claude", tmp_path


def _arrange(situation: str, target: Path, shipped: bytes, older: bytes, elsewhere: Path) -> tuple[Path, bytes] | None:
    """Put ``situation`` at ``target``; (the user's path, its bytes) to hold unchanged, None when nothing is theirs."""
    target.parent.mkdir(parents=True, exist_ok=True)
    elsewhere.mkdir(parents=True, exist_ok=True)
    mine = elsewhere / target.name
    if situation in ("shipped", "older", "users"):
        target.write_bytes({"shipped": shipped, "older": older, "users": b"the user's own words\n"}[situation])
        return (target, target.read_bytes()) if situation == "users" else None
    if situation == "file-link":
        mine.write_bytes(b"linked by the user\n")
        target.symlink_to(mine)
        return mine, mine.read_bytes()
    if situation == "folder-link":
        folder = elsewhere / "their-folder"
        folder.mkdir()
        (folder / target.name).write_bytes(b"in the user's linked folder\n")
        os.rmdir(target.parent) if target.parent.exists() and not any(target.parent.iterdir()) else None
        target.parent.symlink_to(folder)
        return folder / target.name, (folder / target.name).read_bytes()
    if situation == "dangling":
        target.symlink_to(elsewhere / "nowhere")
        return None
    if situation == "folder":
        target.mkdir()
        (target / "inside").write_bytes(b"x")
        return target / "inside", b"x"
    if situation == "unreadable":
        target.write_bytes(b"secret\n")
        target.chmod(0)
        return target, b"secret\n"
    return None


@pytest.mark.parametrize("situation", SITUATIONS)
@pytest.mark.parametrize("entry", sorted(ASSETS))
def test_l11_a_fixed_path_asset_in_every_state(installer, capsys, entry: str, situation: str) -> None:
    module, config, tmp = installer
    relative = ASSETS[entry]
    if situation == "folder-link" and entry == "loop":
        pytest.skip("loop.md sits in the config folder itself, the managed root")
    shipped = (ROOT / "plugin" / relative).read_bytes()
    older = _older(relative) if situation == "older" else b""
    target = config / relative
    held = _arrange(situation, target, shipped, older, tmp / "elsewhere")
    function = {"command": module.copy_commands, "skill": module.copy_skills, "loop": module.install_loop_md}[entry]
    try:
        function(ROOT, overwrite=True) if entry != "loop" else function(ROOT)
        printed = capsys.readouterr().out
    finally:
        if situation == "unreadable":
            target.chmod(0o600)
    if held is not None:
        path, data = held
        assert path.read_bytes() == data
    if situation in ("shipped", "older", "missing"):
        assert target.read_bytes() == shipped
    elif situation == "dangling":
        assert target.is_symlink() and not target.exists()
    else:
        assert str(target) in printed or str(target.parent) in printed, printed


SETTINGS_SITUATIONS = ("shipped", "older", "users", "missing", "file-link", "dangling", "folder", "unreadable",
                       "not-json")


@pytest.mark.parametrize("situation", SETTINGS_SITUATIONS)
def test_l11_l12_settings_json_in_every_state(installer, capsys, situation: str) -> None:
    module, config, tmp = installer
    target = config / "settings.json"
    mine = {"permissions": {"allow": ["Bash(ls:*)"]}, "model": "my-own"}
    if situation == "not-json":
        target.write_bytes(b'{"model": "my-own",}\n')
        held = (target, target.read_bytes())
    elif situation == "users":
        target.write_text(json.dumps(mine), encoding="utf-8")
        held = None
    elif situation == "file-link":
        linked = tmp / "elsewhere" / "settings.json"
        linked.parent.mkdir()
        linked.write_text(json.dumps(mine), encoding="utf-8")
        target.symlink_to(linked)
        held = (linked, linked.read_bytes())
    elif situation == "shipped":
        assert module.register_settings()
        capsys.readouterr()
        held = None
    else:
        held = _arrange(situation, target, b"", b"", tmp / "elsewhere")
        if situation == "older":
            target.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command":
                              f'"{sys.executable}" "{config}/hooks/ai-team-os/cc_task_bridge.py"'}]}]}}),
                              encoding="utf-8")
    try:
        ok = module.register_settings()
        printed = capsys.readouterr().out
    finally:
        if situation == "unreadable":
            target.chmod(0o600)
    if held is not None:
        path, data = held
        assert path.read_bytes() == data
    if situation in ("shipped", "older", "users", "missing"):
        assert ok and not module.FAILED
        settings = json.loads(target.read_text(encoding="utf-8"))
        commands = [hook["command"] for groups in settings["hooks"].values() for group in groups
                    for hook in group["hooks"]]
        assert len(commands) == sum(len(handlers) for _e, _m, handlers in module._surface_commands())
        assert not any("cc_task_bridge" in command for command in commands)
        if situation == "users":
            assert {key: settings[key] for key in mine} == mine
    else:
        assert not ok and module.FAILED and str(target) in printed, printed
        if situation in ("file-link", "dangling"):
            assert '"hooks"' in printed  # what to put in by hand


def test_l12_an_update_into_a_linked_settings_json_fails_and_prints_the_registration(tmp_path) -> None:
    """Through the real updater process: the link and the file it points to stay, the exit code says it failed."""
    box = Box(tmp_path)
    config = box.config("cfg")
    mine = tmp_path / "dotfiles" / "settings.json"
    mine.parent.mkdir()
    mine.write_text(json.dumps({"model": "my-own"}), encoding="utf-8")
    (config / "settings.json").symlink_to(mine)
    result = box.install_into(config)
    assert result.returncode == 1
    assert json.loads(mine.read_text(encoding="utf-8")) == {"model": "my-own"}
    assert (config / "settings.json").is_symlink()
    assert '"hooks"' in result.stdout and str(config / "settings.json") in result.stdout
