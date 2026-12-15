"""Persisted Claude Hook commands execute through the shell after a profile moves."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import install
from aiteam.desktop import layout
from aiteam.hooks import hook_versions
from aiteam.paths import cc_global_config, own_cc_config_dir
from integration.test_desktop_claude_adapter import (
    CHAIN,
    ROOT,
    VENDOR,
    execute,
    read,
    source_install,
    transact,
    write,
)
from integration.test_desktop_claude_adapter import (
    profile as profile,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX Claude Code shell commands")


def _install_hook_probe(target):
    # Stand in for the native launcher. Its Python entry still checks the released Hook and the stub.
    launcher = layout.executable(target.program_root, "aiteam-host")
    dispatch = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                "from aiteam.desktop.host import main; raise SystemExit(main())")
    command = shlex.join([sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", dispatch, str(ROOT / "src")])
    launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
    (target.materials / "plugin/hooks/send_event.py").write_text(
        'import json, os, sys\n'
        'print(json.dumps([__file__, sys.argv[1:], sys.stdin.read(), os.environ.get("CLAUDE_CONFIG_DIR"), '
        'os.environ["AITEAM_DB_PATH"]]))\n'
        'raise SystemExit(7)\n', encoding="utf-8",
    )
    release = install.hook_release(target.materials, version=read(target.version_dir / "build.json")["version"])
    write(target.version_dir / "build.json", {"version": release.version, "hook_releases": {"cc": release.name}})
    database = Path(os.environ["AITEAM_DB_PATH"])
    database.parent.mkdir()
    write(target.program_root / "installation.json", {
        "schema": 1, "initialized": False, "database": str(database), "data_dir": str(database.parent),
        "executable": str(launcher),
    })
    return launcher, release, database


def _session_command(settings):
    return next(handler["command"] for group in read(settings)["hooks"]["SessionStart"] for handler in group["hooks"]
                if "send_event.py" in handler.get("command", ""))


def _connect_with_absolute_hook_commands(target, monkeypatch):
    def absolute_command(prefix, script, args):
        return hook_versions.command_line([*prefix, str(script), *args])

    # Persist the old command and matching fingerprint through the normal connect transaction.
    with monkeypatch.context() as previous_version:
        previous_version.setattr(hook_versions, "cc_command_line", absolute_command)
        transact(target, "connect", "old")


def _invoke(command, target, release, database, root, config_dir):
    env = {**os.environ, "AITEAM_DESKTOP_ROOT": str(target.program_root),
           "AITEAM_DESKTOP_VERSION_DIR": str(target.version_dir), "AITEAM_BUILD_ID": target.version_dir.name}
    if config_dir is None:
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    result = subprocess.run(["/bin/sh", "-c", command], input="from Claude\n", text=True, encoding="utf-8",
                            capture_output=True, timeout=15, env=env)
    assert result.returncode == 7, result.stderr
    assert result.stderr == ""
    assert json.loads(result.stdout) == [str(root / CHAIN / "versions" / release.name / "send_event.py"),
                                        ["SessionStart"], "from Claude\n", config_dir, str(database)]


@pytest.mark.parametrize("scope", ["explicit", "relative", "default"])
def test_claude_hook_command_survives_moving_its_registered_profile(profile, monkeypatch, scope):
    if scope == "default":
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
        root = own_cc_config_dir()
        root.mkdir()
        profile = profile.model_copy(update={"root": root, "global_config": cc_global_config()})
    root = profile.root
    settings = root / "settings.json"
    original = {"theme": "dark", "hooks": {"SessionStart": [{"hooks": [VENDOR]}]}}
    write(settings, original)
    launcher, release, database = _install_hook_probe(profile)
    transact(profile, "connect", "connect")
    command = _session_command(settings)
    assert shlex.split(command)[:3] == [str(launcher), "hook", "cc"]
    _invoke(command, profile, release, database, root, None if scope == "default" else str(root))
    if scope == "default":
        _invoke(command, profile, release, database, root, "")

    moved = root.with_name("移动后 宿主 [甲] $HOME '乙'")
    root.rename(moved)
    assert not root.exists()
    assert _session_command(moved / settings.name) == command
    moved_env = os.path.relpath(moved) if scope == "relative" else str(moved)
    _invoke(command, profile, release, database, moved, moved_env)
    assert read(moved / settings.name)["hooks"]["SessionStart"][0]["hooks"] == [VENDOR]

    # The exact handler is replayable on the registered root after the directory returns.
    moved.rename(root)
    assert execute(profile, "status").ok
    transact(profile, "disconnect", "disconnect")
    assert read(settings) == original
    assert not database.exists()


@pytest.mark.parametrize("repair", [False, True], ids=["withdraw-old", "upgrade-undo-withdraw"])
def test_absolute_package_receipt_can_be_upgraded_or_withdrawn(profile, monkeypatch, repair):
    launcher, _release, database = _install_hook_probe(profile)
    root = profile.root
    settings = root / "settings.json"
    original = {"hooks": {"SessionStart": [{"hooks": [VENDOR, {"type": "prompt", "prompt": "keep"}]}]}}
    write(settings, original)
    _connect_with_absolute_hook_commands(profile, monkeypatch)
    previous = read(settings)
    previous_command = _session_command(settings)
    assert shlex.split(previous_command) == [str(launcher), "hook", "cc", str(root / CHAIN / "send_event.py"),
                                            "SessionStart"]
    assert execute(profile, "status").ok

    target = profile
    if repair:
        next_version = profile.version_dir.with_name("next-build")
        shutil.copytree(profile.version_dir, next_version)
        target = profile.model_copy(update={"version_dir": next_version})
        release = install.hook_release(target.materials, version="2.0.0")
        write(next_version / "build.json", {"version": release.version, "hook_releases": {"cc": release.name}})

        assert execute(target, "repair").changed
        assert execute(target, "repair", "prepare", "repair").ok
        assert read(settings) == previous
        assert execute(target, "repair", "commit", "repair").ok
        updated = _session_command(settings)
        assert updated != previous_command
        _invoke(updated, target, release, database, root, str(root))
        _invoke(previous_command, target, release, database, root, str(root))
        assert execute(target, "repair", "undo", "repair").ok
        assert execute(target, "repair", "finish", "repair").ok
        assert read(settings) == previous
        assert execute(profile, "status").ok
        transact(target, "repair", "upgrade")
        assert _session_command(settings) == updated
        assert execute(target, "status").ok
        assert execute(target, "repair").ok

    transact(target, "disconnect", "withdraw")
    assert read(settings) == original
    assert not profile.global_config.exists()
    assert not database.exists()


def test_upgrade_of_old_package_receipt_preserves_original_source_and_refuses_edited_slot(
        profile, tmp_path, monkeypatch):
    source, chain, python = source_install(profile, tmp_path, monkeypatch)
    pointer = (chain / "CURRENT").read_bytes()
    settings = profile.root / "settings.json"
    original_hook = {"type": "command", "command": install.hook_command("send_event.py", "SessionStart", python=python),
                     "timeout": 61, "statusMessage": "source status"}
    original = {"hooks": {"SessionStart": [{"hooks": [VENDOR, original_hook]}]}}
    global_config = {"mcpServers": {"ai-team-os": {"command": str(python), "args": ["-m", "aiteam.mcp.server"],
                                                   "cwd": str(source)}}}
    write(settings, original)
    write(profile.global_config, global_config)
    _connect_with_absolute_hook_commands(profile, monkeypatch)

    old = read(settings)
    edited = read(settings)
    edited["hooks"]["SessionStart"][0]["hooks"][1]["timeout"] = 62
    write(settings, edited)
    result = execute(profile, "repair", "prepare", "edited")
    assert not result.ok and result.reason == "hook_conflict"
    assert read(settings) == edited
    write(settings, old)

    transact(profile, "repair", "upgrade")
    handlers = read(settings)["hooks"]["SessionStart"][0]["hooks"]
    assert handlers == [VENDOR, {**original_hook, "command": _session_command(settings)}]
    transact(profile, "disconnect", "withdraw")
    assert read(settings) == original
    assert read(profile.global_config) == global_config
    assert (chain / "CURRENT").read_bytes() == pointer
