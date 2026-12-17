"""Claude Code assets follow desktop version and source changes, with recoverable writes."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from unit.desktop.payload_fixture import build_payload

import install
from aiteam import runtime
from aiteam.desktop import adapters, layout, maintenance
from aiteam.desktop.install import window_installation
from aiteam.paths import cc_global_config_for
from aiteam.types import AdapterTarget, RuntimeStatus
from desktop.build import write_resources
from integration.test_desktop_claude_adapter import (
    ROOT,
    SERVER,
    copy_materials,
    read,
    source_install,
    write,
)
from integration.test_desktop_claude_adapter import profile as profile

HELP = "commands/os-help.md"
BUILDER = "agents/builder.md"
DESKTOP_AGENT = "agents/desktop-role.md"


def ship_assets(plugin: Path, files: dict[str, bytes], *, history: tuple[dict[str, bytes], ...] = ()) -> None:
    """Write the templates and the ledger a synthetic release would ship."""
    (plugin / "agent-templates").mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        asset = plugin / name
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(data)
    releases = (*history, files)
    ledgers = {
        "agent-template-ledger.json": {"active": {}, "retired": {}},
        "asset-ledger.json": {"active": {}, "retired": {}},
    }
    for name in sorted(set().union(*releases)):
        digests = sorted({hashlib.sha256(release[name]).hexdigest() for release in releases if name in release})
        ledger_name = "asset-ledger.json"
        if name.startswith("agents/"):
            ledger_name = "agent-template-ledger.json"
        ledgers[ledger_name]["active" if name in files else "retired"][name.removeprefix("agents/")] = digests
    for name, ledger in ledgers.items():
        write(plugin / "config" / name, ledger)


def release_payload(seed: Path, build_id: str, files: dict[str, bytes],
                    *, history: tuple[dict[str, bytes], ...] = ()) -> Path:
    version = build_payload(seed, build_id)
    materials = version / "materials"
    copy_materials(materials)
    ship_assets(materials / "plugin", files, history=history)
    build = read(version / "build.json")
    build["hook_releases"] = {"cc": install.hook_release(materials, version=build["version"]).name}
    write(version / "build.json", build)
    write_resources(version)
    return version


def install_desktop(profile: AdapterTarget, medium: Path, monkeypatch: pytest.MonkeyPatch) -> AdapterTarget:
    seed = medium.parents[1]
    for name, value in {
        "LOCALAPPDATA": Path.home() / "AppData/Local",
        "XDG_DATA_HOME": Path.home() / ".local/share",
        "AITEAM_DESKTOP_ROOT": seed,
        "AITEAM_DESKTOP_VERSION_DIR": medium,
        "AITEAM_BUILD_ID": medium.name,
    }.items():
        monkeypatch.setenv(name, str(value))
    application = seed / "desktop-test-shell"
    application.touch()
    root = window_installation(application, explicit=True, login=False)
    return profile.model_copy(update={"program_root": root, "version_dir": layout.selected_version(root)})


def test_desktop_update_and_rollback_restore_the_selected_release(profile, tmp_path, monkeypatch):
    from unit.desktop.payload_fixture import SelfChecks

    SelfChecks(monkeypatch)
    # Given the old build and its release ledger lack both the later bytes and later paths.
    skill = "skills/previous-guide/SKILL.md"
    old_files = {HELP: b"old help\n", skill: b"retired skill\n"}
    new_files = {HELP: b"new help\n", DESKTOP_AGENT: b"new agent\n", "loop.md": b"new loop\n"}
    older = release_payload(tmp_path / "older", "old", old_files)
    newer = release_payload(tmp_path / "newer", "new", new_files, history=(old_files,))
    target = install_desktop(profile, older, monkeypatch)
    stopped = RuntimeStatus(ok=True, state="stopped", url=target.api_url, port=1, db_path=os.environ["AITEAM_DB_PATH"])
    monkeypatch.setattr(runtime, "inspect", lambda **_: stopped)
    monkeypatch.setattr(runtime, "apply", lambda *_a, **_kw: pytest.fail("offline service was started"))
    adapters.change([target], "connect")
    assert (target.root / HELP).read_bytes() == old_files[HELP]
    assert (target.root / skill).read_bytes() == old_files[skill]

    # When the user updates, edits a newly shipped file, and rolls the desktop program back.
    preview = maintenance.run("update", payload=newer.parents[1], dry_run=True)
    assert len(preview["profiles"][0]["changes"]) == 1
    assert "1 条命令" in preview["profiles"][0]["changes"][0]
    assert "1 个 agent 模板" in preview["profiles"][0]["changes"][0]
    assert (target.root / HELP).read_bytes() == old_files[HELP]
    assert maintenance.run("update", payload=newer.parents[1])["build_id"] == "new"
    for name, data in new_files.items():
        assert (target.root / name).read_bytes() == data
    assert not (target.root / skill).parent.exists()
    edited = target.root / DESKTOP_AGENT
    edited.write_bytes(b"user's new agent\n")
    assert maintenance.run("rollback", dry_run=True)["profiles"][0]["kept"] == [DESKTOP_AGENT]
    rolled_back = maintenance.run("rollback")
    assert rolled_back["build_id"] == "old"
    assert rolled_back["profiles"][0]["kept"] == [DESKTOP_AGENT]

    # Then old originals return, newer originals retire, and the user's edit retains its bytes.
    for name, data in old_files.items():
        assert (target.root / name).read_bytes() == data
    assert not (target.root / "loop.md").exists()
    assert edited.read_bytes() == b"user's new agent\n"
    adapters.change([target], "disconnect")
    assert not (target.root / HELP).exists()
    assert not (target.root / skill).exists()
    assert edited.read_bytes() == b"user's new agent\n"


def test_disconnect_restores_original_source_and_switch_uses_current_source(profile, tmp_path, monkeypatch):
    # Given a source installation that the desktop app takes over.
    source, _, python = source_install(profile, tmp_path, monkeypatch)
    source_original = {BUILDER: b"original source template\n"}
    desktop = {BUILDER: b"desktop template\n", DESKTOP_AGENT: b"desktop-only template\n"}
    ship_assets(source / "plugin", source_original)
    install.copy_agent_templates(source)
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})
    ship_assets(profile.materials / "plugin", desktop, history=(source_original,))
    adapters.change([profile], "connect")
    template = profile.root / BUILDER
    desktop_only = profile.root / DESKTOP_AGENT
    assert template.read_bytes() == desktop[BUILDER]
    assert desktop_only.read_bytes() == desktop[DESKTOP_AGENT]

    # When the source updates while the desktop app controls the profile, then the user disconnects.
    source_current = {BUILDER: b"updated source template\n"}
    ship_assets(source / "plugin", source_current, history=(source_original, desktop))
    adapters.change([profile], "disconnect")

    # Then the original asset bytes return. An explicit switch uses the updated source's assets.
    assert template.read_bytes() == source_original[BUILDER]
    assert not desktop_only.exists()
    adapters.change([profile], "connect")
    assert template.read_bytes() == desktop[BUILDER]
    destination = profile.model_copy(update={"source_root": source, "source_python": python})
    result, = adapters.change([destination], "connect")
    assert result.provider == "source"
    assert template.read_bytes() == source_current[BUILDER]
    assert not desktop_only.exists()

    # A per-profile check or repair must use the selected source even when invoked from the package.
    assert not adapters.change([profile], "status")[0].changes
    template.unlink()
    assert adapters.change([profile], "repair")[0].provider == "source"
    assert template.read_bytes() == source_current[BUILDER]
    assert not desktop_only.exists()


CRASH_DURING_PUBLICATION = """
import os, signal, sys
from pathlib import Path
from aiteam.desktop import adapters
from aiteam.services import managed_paths
from aiteam.types import AdapterTarget

targets = [AdapterTarget.model_validate_json(value) for value in sys.argv[1:3]]
interrupted_at = Path(sys.argv[3])
write = managed_paths.write_bytes

def write_then_exit(root, path, data, **kwargs):
    result = write(root, path, data, **kwargs)
    if path == interrupted_at:
        if os.name == "posix":
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(73)
    return result

managed_paths.write_bytes = write_then_exit
adapters.change(targets, "connect")
"""


def test_repair_reverses_interrupted_asset_writes_across_profiles(profile, tmp_path, monkeypatch):
    # Given two profiles prepared together and a process killed during publication of the second root.
    shipped = b"desktop help command\n"
    medium = release_payload(tmp_path / "medium", "desktop", {HELP: shipped})
    first = install_desktop(profile, medium, monkeypatch)
    other_root = tmp_path.resolve() / "Second Claude"
    other_root.mkdir()
    second = first.model_copy(update={"root": other_root, "global_config": cc_global_config_for(other_root)})
    child = subprocess.run(
        [sys.executable, "-B", "-c", CRASH_DURING_PUBLICATION, first.model_dump_json(), second.model_dump_json(),
         str(second.root / HELP)],
        cwd=first.root, env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, timeout=30,
    )
    assert child.returncode == (-signal.SIGKILL if os.name == "posix" else 73), child.stdout + child.stderr
    assert (first.root / HELP).read_bytes() == (second.root / HELP).read_bytes() == shipped

    # When the user runs desktop repair, observe which physical root is undone first.
    undo_order = []
    execute = adapters.execute

    def track_undo(target, action, phase, operation):
        if phase == "undo":
            undo_order.append(target.root)
        return execute(target, action, phase, operation)

    monkeypatch.setattr(adapters, "execute", track_undo)
    assert maintenance.run("repair")["ok"]

    # Then repair undoes the writes in reverse root order and both profiles can be connected again.
    assert undo_order == [second.root, first.root]
    for target in (first, second):
        assert not (target.root / HELP).exists()
        status, = adapters.change([target], "status")
        assert status.provider == "none"
    adapters.change([first, second], "connect")
    assert (first.root / HELP).read_bytes() == (second.root / HELP).read_bytes() == shipped
