"""Claude 接入只操作临时用户配置，进程中断后从持久化字段重入。"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import install
from aiteam.desktop import layout
from aiteam.paths import CC_DEFAULT_CONFIG_DIR, CC_DEFAULT_GLOBAL_CONFIG, cc_global_config
from aiteam.types import AdapterTarget

ROOT = Path(__file__).resolve().parents[2]
CHAIN = Path("hooks/ai-team-os")
SERVER = "ai-team-os"
GUARD = "turn_end_guard.py"  # Retired. Releases up to v1.18.2 register it on Stop and UserPromptSubmit.
VENDOR = {"type": "command", "command": "echo vendor", "timeout": 42}


def write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def execute(*args, **kwargs):
    return importlib.import_module("aiteam.desktop.claude_adapter").execute(*args, **kwargs)



def copy_materials(path):
    for location in ("plugin/hooks", "src/aiteam/hooks"):
        shutil.copytree(ROOT / location, path / location, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(ROOT / "install.py", path)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    home = tmp_path / "home"
    data = tmp_path / "data"
    folder = tmp_path / "自定义 Claude"
    temp = tmp_path / "temp"
    codex = tmp_path / "codex"
    for path in (home, folder, temp, codex):
        path.mkdir()
    for key, value in {
        "HOME": home, "USERPROFILE": home, "CLAUDE_CONFIG_DIR": folder, "CODEX_HOME": codex,
        "TMPDIR": temp, "TMP": temp, "TEMP": temp, "AITEAM_DATA_DIR": data,
        "AITEAM_DB_PATH": data / "unused.sqlite",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.chdir(temp)
    program = tmp_path / "桌面 Program"
    version = program / "versions" / "test"
    materials = version / "materials"
    copy_materials(materials)
    release = install.hook_release(ROOT)
    write(version / "build.json", {"version": release.version, "hook_releases": {"cc": release.name}})
    for entry in ("aiteam", "aiteam-host"):
        launcher = layout.executable(program, entry)
        launcher.write_text("fixture launchers are never invoked", encoding="utf-8")
        launcher.chmod(0o755)
    return AdapterTarget(host="cc", root=folder, global_config=cc_global_config(), program_root=program,
                         version_dir=version, api_url="http://127.0.0.1:1")


def transact(target, action, operation):
    for phase in ("prepare", "commit", "finish"):
        result = execute(target, action, phase, operation)
        assert result.ok, (phase, result)
    return result


@pytest.mark.parametrize("default", [True, False], ids=["default", "explicit"])
def test_connect_and_disconnect_only_the_selected_user_scope(profile, monkeypatch, default):
    # Given both scopes have user data and only one scope was selected.
    default_root = Path(CC_DEFAULT_CONFIG_DIR).expanduser()
    default_root.mkdir()
    default_mcp = Path(CC_DEFAULT_GLOBAL_CONFIG).expanduser()
    if default:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
        target = profile.model_copy(update={"root": default_root, "global_config": cc_global_config()})
        untouched = profile.global_config
    else:
        target, untouched = profile, default_mcp
    untouched.write_bytes(b'{"notReadingThisRoot":true}\n')
    original = {"theme": "dark", "hooks": {"SessionStart": [{"hooks": [VENDOR]}]}}
    settings = target.root / "settings.json"
    write(settings, original)
    unrelated = {"command": "other-tool", "env": {"USER_VALUE": "preserve"}}
    write(target.global_config, {"mcpServers": {"vendor": unrelated}, "projects": {}})
    before = settings.read_bytes(), target.global_config.read_bytes()

    # When previewing or preparing, the current registration is unchanged.
    assert execute(target, "connect").ok
    assert execute(target, "connect", "prepare", "connect").ok
    assert (settings.read_bytes(), target.global_config.read_bytes()) == before
    assert not (target.root / CHAIN / "CURRENT").exists()
    assert execute(target, "connect", "commit", "connect").ok
    assert execute(target, "connect", "finish", "connect").ok

    # Then only the selected MCP and hook slots change.
    from aiteam.hooks import hook_core, hook_versions

    assert read(target.global_config)["mcpServers"][SERVER] == {
        "command": str(layout.executable(target.program_root, "aiteam")), "args": ["mcp"]}
    entry = next(h for group in read(settings)["hooks"]["SessionStart"] for h in group["hooks"]
                 if "aiteam-host" in h["command"] and "send_event.py" in h["command"])
    expected = str(target.root / CHAIN / "send_event.py") if os.name == "nt" else (
        hook_core.cc_main_chain_command_dir() + "/send_event.py"
    )
    assert hook_versions.command_args(entry["command"]) == [
        str(layout.executable(target.program_root, "aiteam-host")), "hook", "cc",
        expected, "SessionStart",
    ]
    assert execute(target, "status").provider == "package"
    transact(target, "disconnect", "disconnect")
    assert read(settings) == original
    assert read(target.global_config) == {"mcpServers": {"vendor": unrelated}, "projects": {}}
    assert untouched.read_bytes() == b'{"notReadingThisRoot":true}\n'


@pytest.mark.parametrize("registry,enabled", [
    ({"plugins": {"ai-team-os@market": [{}]}}, {}),
    ({"plugins": {"ai-team-os@market": [{}]}}, {"ai-team-os@market": True}),
    ("broken", {}),
], ids=["possibly-enabled", "enabled", "unreadable"])
def test_active_or_unknown_old_plugin_refuses_writes(profile, registry, enabled):
    settings = profile.root / "settings.json"
    write(settings, {"enabledPlugins": enabled})
    installed = profile.root / "plugins/installed_plugins.json"
    write(installed, registry)
    before = settings.read_bytes(), installed.read_bytes()
    outcome = execute(profile, "connect", "prepare", "connect")
    assert not outcome.ok and outcome.reason in {"plugin_conflict", "unknown_config"}
    assert (settings.read_bytes(), installed.read_bytes()) == before
    assert not profile.global_config.exists()
    assert not (profile.root / CHAIN).exists()


def test_disabled_plugin_and_user_changes_survive(profile):
    settings = profile.root / "settings.json"
    enabled = {"ai-team-os@market": False}
    write(settings, {"enabledPlugins": enabled})
    installed = profile.root / "plugins/installed_plugins.json"
    write(installed, {"plugins": {"ai-team-os@market": [{}]}})
    before = installed.read_bytes()
    transact(profile, "connect", "connect")

    custom = read(settings)
    custom["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 90
    write(settings, custom)
    assert not execute(profile, "disconnect", "prepare", "disconnect").ok
    assert read(settings) == custom
    assert installed.read_bytes() == before


def test_existing_same_name_mcp_is_not_taken_over(profile):
    existing = {"mcpServers": {SERVER: {"type": "http", "url": "https://example.invalid/mcp"}}}
    write(profile.global_config, existing)
    assert not execute(profile, "connect").ok
    assert read(profile.global_config) == existing
    assert not (profile.root / CHAIN).exists()


CRASH = """
import os, signal, sys
from pathlib import Path
from aiteam.desktop import claude_adapter
from aiteam.services import managed_paths
from aiteam.types import AdapterTarget

target = AdapterTarget.model_validate_json(sys.argv[1])
write = managed_paths.write_bytes

def interrupted(root, path, data, **kwargs):
    result = write(root, path, data, **kwargs)
    if path == Path(sys.argv[2]):
        if os.name == "posix":
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(73)
    return result

managed_paths.write_bytes = interrupted
print(claude_adapter.execute(target, "connect", "commit", "interrupted"), flush=True)
"""


@pytest.mark.parametrize("recover", ["commit", "undo"])
def test_recover_after_process_dies_between_registration_writes(profile, recover):
    settings = profile.root / "settings.json"
    write(settings, {"theme": "light"})
    interrupted_at = profile.global_config
    assert execute(profile, "connect", "prepare", "interrupted").ok
    child = subprocess.run([sys.executable, "-c", CRASH, profile.model_dump_json(), str(interrupted_at)],
                           cwd=settings.parent, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                           capture_output=True, timeout=20)
    assert child.returncode == (-signal.SIGKILL if os.name == "posix" else 73), child.stdout + child.stderr
    assert read(interrupted_at)["mcpServers"][SERVER]["args"] == ["mcp"]
    write(settings, {**(read(settings) if settings.exists() else {}), "theme": "dark"})
    outcome = execute(profile, "connect", recover, "interrupted")
    assert outcome.ok, outcome
    assert execute(profile, "connect", recover, "interrupted").ok
    assert execute(profile, "connect", "finish", "interrupted").ok
    assert read(settings)["theme"] == "dark"
    if recover == "commit":
        assert execute(profile, "status").provider == "package"
    else:
        assert SERVER not in (read(interrupted_at) if interrupted_at.exists() else {}).get("mcpServers", {})
        assert "hooks" not in read(settings)


def test_plugin_self_heal_stops_before_manifest_or_install_writes(profile, tmp_path, monkeypatch):
    plugin = tmp_path / "legacy-plugin"
    shutil.copytree(ROOT / "plugin/hooks", plugin / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(ROOT / "plugin/.mcp.json", plugin / ".mcp.json")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    write(profile.root / CHAIN / ".chain-owner.json", {
        "installed_by": "package", "baseline": str(profile.program_root), "version": "test"})
    before = {path: path.read_bytes() for path in plugin.rglob("*") if path.is_file()}
    code = """
import runpy, sys
def audit(event, _args):
    if event in ("subprocess.Popen", "socket.connect", "os.exec"):
        raise SystemExit(91)
sys.addaudithook(audit)
runpy.run_path(sys.argv[1], run_name="__main__")
"""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONDONTWRITEBYTECODE"}
    child = subprocess.run([sys.executable, "-c", code, str(plugin / "hooks/auto_install.py")],
                           cwd=profile.root, input="{}", text=True, capture_output=True, timeout=20, env=environment)
    assert child.returncode == 0, child.stdout + child.stderr
    assert {path: path.read_bytes() for path in plugin.rglob("*") if path.is_file()} == before
    assert not Path(os.environ["AITEAM_DATA_DIR"]).exists()


def source_install(profile, tmp_path, monkeypatch):
    """A temporary editable layout recognized by the installer's real import probe."""
    root = tmp_path / "旧源码"
    copy_materials(root)
    source_package = root / "src/aiteam"
    (source_package / "mcp").mkdir(parents=True)
    shutil.copy2(ROOT / "src/aiteam/__init__.py", source_package)
    shutil.copy2(ROOT / "src/aiteam/mcp/server.py", source_package / "mcp")
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "user-packages"))
    python = Path(sys.executable).resolve()
    if sys.prefix != sys.base_prefix:
        python = Path(sys._base_executable).resolve()
    site_path = subprocess.run([str(python), "-m", "site", "--user-site"], text=True, check=True,
                               capture_output=True, timeout=20).stdout.strip()
    site = Path(site_path)
    version = install.source_version(root)
    metadata = site / f"ai_team_os-{version}.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(f"Name: ai-team-os\nVersion: {version}\n", encoding="utf-8")
    (site / "aiteam_test.pth").write_text(str(root / "src") + "\n", encoding="utf-8")
    assert install.package_problem(root, python=python) is None
    from aiteam.hooks import hook_versions

    chain = profile.root / CHAIN
    release = install.hook_release(root)
    plan = hook_versions.plan(profile.root, chain, release, installed_by="source")
    hook_versions.apply(plan, owner={"installed_by": "source", "baseline": str(root), "version": version})
    return root, chain, python


def test_system_install_probe_does_not_inherit_the_desktop_launchers_disabled_user_site(
        profile, tmp_path, monkeypatch):
    root, _, python = source_install(profile, tmp_path, monkeypatch)
    monkeypatch.setenv("PYTHONNOUSERSITE", "1")
    monkeypatch.setenv("AITEAM_DESKTOP_ROOT", str(profile.program_root))
    assert install.package_problem(root, python=python) is None


def test_source_previous_values_and_third_party_slots_survive_round_trip(profile, tmp_path, monkeypatch):
    source, chain, python = source_install(profile, tmp_path, monkeypatch)
    old_hook = {"type": "command", "command": install.hook_command("send_event.py", "SessionStart", python=python),
                "timeout": 61}
    settings = profile.root / "settings.json"
    original_group = {"hooks": [VENDOR, old_hook, {"type": "prompt", "prompt": "keep me"}]}
    original_settings = {"hooks": {"SessionStart": [original_group]}}
    write(settings, original_settings)
    mcp = {"type": "stdio", "command": str(python), "args": ["-m", "aiteam.mcp.server"],
           "env": {"MY_PROXY_OPTION": "fixture-user-value"}, "cwd": str(source)}
    write(profile.global_config, {"mcpServers": {SERVER: mcp}})
    original_pointer = (chain / "CURRENT").read_bytes()

    transact(profile, "connect", "from-source")
    installed = read(settings)["hooks"]["SessionStart"][0]["hooks"]
    assert installed[0] == VENDOR and installed[2] == original_group["hooks"][2]
    assert installed[1]["timeout"] == 61 and "aiteam-host" in installed[1]["command"]
    installed_mcp = read(profile.global_config)["mcpServers"][SERVER]
    assert installed_mcp["env"] == mcp["env"] and installed_mcp["cwd"] == mcp["cwd"]
    for record in (profile.program_root / "profiles").rglob("*.json"):
        contents = record.read_text(encoding="utf-8")
        assert "fixture-user-value" not in contents and "keep me" not in contents

    transact(profile, "disconnect", "restore-source")
    assert read(settings) == original_settings
    assert read(profile.global_config) == {"mcpServers": {SERVER: mcp}}
    assert (chain / "CURRENT").read_bytes() == original_pointer
    assert read(chain / ".chain-owner.json")["baseline"] == str(source)
    assert execute(profile, "status").provider == "source"


def another_build(target, name, *, registers_guard=False, appended=""):
    """A further build of the same program, optionally from before the guard was retired; ``appended`` goes
    to the end of its install.py."""
    from aiteam.assets.os_manifest import installer

    version = target.version_dir.with_name(name)
    materials = version / "materials"
    copy_materials(materials)
    with (materials / "plugin/hooks/send_event.py").open("a", encoding="utf-8") as script:
        script.write(f"\n# {name}\n")
    if registers_guard:
        (materials / "plugin/hooks" / GUARD).write_text("", encoding="utf-8")
        with (materials / "install.py").open("a", encoding="utf-8") as script:
            script.write(
                f'\nPROCESS_HOOKS.append(("Stop", "", [("{GUARD}", "", 5)]))\nPROCESS_HOOK_SCRIPTS += ("{GUARD}",)\n'
                f'RETIRED_HOOK_SCRIPTS = tuple(name for name in RETIRED_HOOK_SCRIPTS if name != "{GUARD}")\n')
    with (materials / "install.py").open("a", encoding="utf-8") as script:
        script.write(appended)
    release = installer(materials).hook_release(materials)
    write(version / "build.json", {"version": release.version, "hook_releases": {"cc": release.name}})
    return target.model_copy(update={"version_dir": version})


def registered_commands(target):
    return [handler["command"] for groups in read(target.root / "settings.json").get("hooks", {}).values()
            for group in groups for handler in group["hooks"]]


def run_guard(target):
    """What the desktop launcher does for a session that still has the retired entry registered."""
    from aiteam.desktop.hooks import run_hook

    release = read(target.version_dir / "build.json")["hook_releases"]["cc"]
    return run_hook("cc", target.root / CHAIN / GUARD, [], release)


def guarded_source_install(profile, tmp_path, monkeypatch):
    """A source install with the guard's entry in its hook chain; returns how it registers a script."""
    from aiteam.hooks import hook_versions

    _source, chain, python = source_install(profile, tmp_path, monkeypatch)
    (chain / GUARD).write_bytes(hook_versions.stub_bytes())
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})

    def registered(script, arg=""):
        return {"type": "command", "command": install.hook_command(script, arg, python=python), "timeout": 5}

    return registered


@pytest.mark.parametrize("ending", ["disconnect", "detach"])
def test_retired_source_registrations_follow_the_connection(profile, tmp_path, monkeypatch, ending):
    from aiteam.hooks import hook_versions

    # Given a source install that still registers the guard.
    registered = guarded_source_install(profile, tmp_path, monkeypatch)
    original = {"theme": "dark", "hooks": {
        "Stop": [{"hooks": [registered("send_event.py", "Stop"), registered(GUARD), VENDOR]}],
        "UserPromptSubmit": [{"hooks": [registered(GUARD, "user-prompt")]}],
    }}
    write(profile.root / "settings.json", original)

    # When the desktop app takes the profile over, then updates and repairs it.
    transact(profile, "connect", "take-over")
    newer = another_build(profile, "newer")
    transact(newer, "connect", "update")
    transact(newer, "repair", "repair")

    # Then every OS command goes through the launcher, where the guard runs nothing.
    launcher = str(layout.executable(profile.program_root, "aiteam-host"))
    commands = registered_commands(newer)
    assert {hook_versions.command_args(command)[0] for command in commands} == {launcher, "echo"}
    assert sum(GUARD in command for command in commands) == 2 and run_guard(newer) == 0
    assert execute(newer, "status").ok
    transact(newer, ending, "leave")
    if ending == "disconnect":
        assert read(profile.root / "settings.json") == original
        assert execute(newer, "status").provider == "source"
    else:
        assert registered_commands(newer) == [VENDOR["command"]]
        assert execute(newer, "status").provider == "none"


def test_update_accepts_a_script_the_new_build_retired(profile):
    # Given a profile connected by a build that still ships and registers the guard.
    older = another_build(profile, "older", registers_guard=True)
    transact(older, "connect", "connect")
    assert any(GUARD in command for command in registered_commands(older))
    # When the program moves to a build that retired it.
    transact(profile, "connect", "update")
    # Then the profile is on the new build, the leftover entry runs nothing and withdrawing removes it.
    result = execute(profile, "status")
    assert result.ok and result.hook_version == read(profile.version_dir / "build.json")["hook_releases"]["cc"]
    assert run_guard(profile) == 0
    transact(profile, "disconnect", "leave")
    assert not (profile.root / "settings.json").exists()


@pytest.mark.parametrize("line", ["pasted", "reused"])
def test_users_own_guard_line_stays_with_the_user(profile, tmp_path, monkeypatch, line):
    # Given the installer's two registrations and a line of the user's own: the module form v1.18.2's
    # settings example had users paste, or the installed command reused on an event no release used.
    registered = guarded_source_install(profile, tmp_path, monkeypatch)
    event, own = {
        "pasted": ("Stop", {"type": "command", "command": "python3 -m aiteam.hooks.turn_end_guard", "timeout": 5}),
        "reused": ("SubagentStop", registered(GUARD)),
    }[line]
    hooks = {"Stop": [{"hooks": [registered(GUARD)]}],
             "UserPromptSubmit": [{"hooks": [registered(GUARD, "user-prompt")]}]}
    hooks.setdefault(event, []).append({"hooks": [own]})
    write(profile.root / "settings.json", {"hooks": hooks})
    # When the profile is connected, updated, repaired and released without its source registrations.
    newer = another_build(profile, "newer")
    transact(profile, "connect", "take-over")
    transact(newer, "connect", "update")
    transact(newer, "repair", "repair")
    transact(newer, "detach", "leave")
    # Then only the user's line is left, as it was.
    assert registered_commands(newer) == [own["command"]]
    assert read(profile.root / "settings.json")["hooks"][event][-1] == {"hooks": [own]}


def test_project_mcp_duplicate_is_left_in_its_project(profile, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    local = project / ".mcp.json"
    write(local, {"mcpServers": {SERVER: {"command": sys.executable, "args": ["-m", "aiteam.mcp.server"]}}})
    before = local.read_bytes()
    result = execute(profile, "connect", "prepare", "project-conflict")
    assert not result.ok and result.reason == "project_mcp_conflict"
    assert local.read_bytes() == before
    assert not profile.global_config.exists()
    assert not (profile.root / CHAIN).exists()


@pytest.mark.parametrize(("entry", "extra"), [
    ("install.py", ["--rollback"]),
    ("install.py", []),
    ("scripts/update.py", ["--offline"]),
    ("scripts/uninstall.py", ["--dry-run"]),
], ids=["rollback", "install", "update", "uninstall"])
def test_source_scripts_defer_before_touching_package_profile(profile, entry, extra):
    transact(profile, "connect", "package")
    config_paths = [profile.root / "settings.json", profile.root / CHAIN / "CURRENT", profile.global_config]
    before = {path: path.read_bytes() for path in config_paths}
    result = subprocess.run([sys.executable, "-B", str(ROOT / entry), "--config-dir", str(profile.root), *extra],
                            cwd=profile.root, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                            text=True, input="", capture_output=True, timeout=20)
    assert result.returncode == 1 and "desktop app owns" in result.stdout, result.stdout + result.stderr
    assert {path: path.read_bytes() for path in config_paths} == before


def test_package_origin_is_reported_even_with_an_old_plugin_entry(profile):
    from aiteam.services.notices import install_kind
    from aiteam.services.notices.catalog import CATALOG

    transact(profile, "connect", "package")
    write(profile.root / "plugins/installed_plugins.json", {"plugins": {"ai-team-os@market": [{}]}})
    kind = install_kind.detect_sync("cc")
    assert kind.kind == "cc-package" and kind.variant in CATALOG["release_available"].variants


def test_source_copy_repair_refuses_package_profile_before_planning_files(profile):
    from aiteam.services import config_change

    transact(profile, "connect", "package")
    with pytest.raises(config_change.ConfigChangeError, match="desktop app owns"):
        config_change.preview("sync_installed_copies")


@pytest.mark.parametrize("replace", [None, "mismatched"], ids=["missing", "wrong-release"])
def test_unsupported_build_has_no_registration_or_pointer(profile, replace):
    build_path = profile.version_dir / "build.json"
    build = read(build_path)
    build["hook_releases"] = {} if replace is None else {"cc": replace}
    write(build_path, build)
    result = execute(profile, "connect", "prepare", "invalid-build")
    assert not result.ok and result.reason == "invalid_build"
    assert not (profile.root / CHAIN).exists()
    assert not profile.global_config.exists()
    assert not (profile.program_root / "profiles").exists()


def test_flat_source_round_trip_and_undo_of_disconnect(profile, tmp_path, monkeypatch):
    from aiteam.hooks import hook_versions

    source, chain, python = source_install(profile, tmp_path, monkeypatch)
    shutil.rmtree(chain)
    chain.mkdir()
    old_file = (source / "plugin/hooks/send_event.py").read_bytes() + b"\n# Older release.\n"
    (chain / "send_event.py").write_bytes(old_file)
    (chain / "user.txt").write_bytes(b"keep user file")
    data = Path(os.environ["AITEAM_DATA_DIR"])
    data.mkdir()
    hook_versions.append_install_record(data, {
        "host": "cc", "kind": "source", "baseline": str(source), "config_dir": str(profile.root),
    })
    registered = {"type": "command", "command": hook_versions.command_line(
        [str(python), "-m", "aiteam.hooks.send_event", "SessionStart"])}
    settings = profile.root / "settings.json"
    original = {"hooks": {"SessionStart": [{"hooks": [registered]}]}}
    write(settings, original)
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})

    transact(profile, "connect", "from-flat")
    assert (chain / "send_event.py").read_bytes() == hook_versions.stub_bytes()
    assert execute(profile, "disconnect", "prepare", "flat-back").ok
    assert execute(profile, "disconnect", "commit", "flat-back").ok
    assert (chain / "send_event.py").read_bytes() == old_file
    assert not (chain / "CURRENT").exists()

    assert execute(profile, "disconnect", "undo", "flat-back").ok
    assert (chain / "send_event.py").read_bytes() == hook_versions.stub_bytes()
    assert execute(profile, "disconnect", "commit", "flat-back").ok
    assert execute(profile, "disconnect", "finish", "flat-back").ok
    assert (chain / "send_event.py").read_bytes() == old_file
    assert (chain / "user.txt").read_bytes() == b"keep user file"
    assert read(settings) == original
    assert execute(profile, "status").provider == "source"


def test_source_switch_then_undo_keeps_initial_connection(profile, tmp_path, monkeypatch):
    source, _chain, python = source_install(profile, tmp_path, monkeypatch)
    # Start this separate scenario with no source registration or owned chain.
    shutil.rmtree(profile.root / CHAIN)
    transact(profile, "connect", "package")
    settings = profile.root / "settings.json"
    original = read(settings), read(profile.global_config)
    target = profile.model_copy(update={"source_root": source, "source_python": python})
    assert execute(target, "connect", "prepare", "source").ok
    assert execute(target, "connect", "commit", "source").ok
    assert read(profile.global_config)["mcpServers"][SERVER]["command"] == str(python)
    assert execute(target, "connect", "undo", "source").ok
    assert execute(target, "connect", "finish", "source").ok
    assert (read(settings), read(profile.global_config)) == original
    assert execute(profile, "status").provider == "package"


def test_handler_command_change_after_prepare_blocks_disconnect(profile):
    transact(profile, "connect", "original")
    assert execute(profile, "disconnect", "prepare", "withdraw").ok
    path = profile.root / "settings.json"
    changed = read(path)
    changed["hooks"]["SessionStart"][0]["hooks"][0]["command"] += " changed-by-user"
    write(path, changed)
    before = profile.global_config.read_bytes()
    result = execute(profile, "disconnect", "commit", "withdraw")
    assert not result.ok and result.reason == "hook_conflict"
    assert read(path) == changed
    assert profile.global_config.read_bytes() == before


@pytest.mark.parametrize("missing", ["checkout", "interpreter"])
def test_disconnect_reports_missing_source_and_detach_is_reversible(profile, tmp_path, monkeypatch, missing):
    if missing == "interpreter" and os.name == "nt":
        pytest.skip("Creating an interpreter symlink may require Windows administrator rights")
    source, chain, python = source_install(profile, tmp_path, monkeypatch)
    if missing == "interpreter":
        linked_python = tmp_path / python.name
        linked_python.symlink_to(python)
        python = linked_python
    old_hook = {"type": "command", "command": install.hook_command("send_event.py", "SessionStart", python=python),
                "timeout": 61}
    bootstrap = {"type": "command", "command": install.hook_command("session_bootstrap.py", python=python)}
    settings = profile.root / "settings.json"
    prompt = {"type": "prompt", "prompt": "keep me"}
    group = {"matcher": "startup", "hooks": [VENDOR, old_hook, prompt, bootstrap]}
    write(settings, {"theme": "dark", "hooks": {"SessionStart": [group]}})
    global_settings = {"mcpServers": {"vendor": {"command": "other-tool"}}, "projects": {}}
    write(profile.global_config, {"mcpServers": {**global_settings["mcpServers"], SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}, "projects": {}})
    transact(profile, "connect", "migrate")
    vendor_group = {"matcher": "resume", "hooks": [VENDOR]}
    edited = read(settings)
    edited["hooks"]["SessionStart"].append(vendor_group)
    write(settings, edited)
    missing_path = source if missing == "checkout" else python
    missing_path.rename(missing_path.with_name("moved"))
    installed = read(settings), read(profile.global_config)
    pointer = chain / "CURRENT"
    package_version = pointer.read_text(encoding="utf-8")
    files = [settings, profile.global_config, pointer, chain / ".chain-owner.json"]
    unchanged = {path: path.read_bytes() for path in files}

    for phase in ("preview", "prepare"):
        result = execute(profile, "disconnect", phase, "restore")
        assert not result.ok and result.reason == "cc_prior_source_missing", result
        assert str(missing_path) in result.message
        assert {path: path.read_bytes() for path in files} == unchanged

    preview = execute(profile, "detach")
    assert preview.ok and preview.changed and preview.needs_reload, preview
    assert "原源码注册不会恢复" in preview.message
    operation = "detach-source"
    assert execute(profile, "detach", "prepare", operation).ok
    assert {path: path.read_bytes() for path in files} == unchanged
    for attempt in range(2):
        outcome = execute(profile, "detach", "commit", operation)
        assert outcome.ok, outcome
        assert outcome.changed == (attempt == 0)
        if outcome.changed:
            assert "已跳过原源码注册的恢复" in outcome.message
        assert read(settings) == {
            "theme": "dark", "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [VENDOR, prompt]},
                                                      vendor_group]}}
        assert read(profile.global_config) == global_settings
        assert not pointer.exists()
        assert not (chain / ".chain-owner.json").exists()
    assert execute(profile, "detach", "undo", operation).ok
    assert (read(settings), read(profile.global_config)) == installed
    assert pointer.read_text(encoding="utf-8") == package_version
    assert execute(profile, "detach", "finish", operation).ok
    assert execute(profile, "status").provider == "package"
    transact(profile, "detach", "detach-again")
    result = execute(profile, "status")
    assert result.ok and result.provider == result.transport == "none"


@pytest.mark.parametrize(("failure", "reason"), [
    ("missing-version", "source_unavailable"),
    ("missing-package-metadata", "source_unavailable"),
    ("managed-hook-changed", "hook_conflict"),
    ("managed-group-changed", "hook_conflict"),
    ("user-mcp-fields", "mcp_conflict"),
    ("user-hook-fields", "hook_conflict"),
    ("invalid-mcp", "profile_conflict"),
], ids=["missing-version", "missing-package-metadata", "managed-hook-changed", "managed-group-changed",
        "user-mcp-fields", "user-hook-fields", "invalid-mcp"])
def test_source_detach_refuses_conflicts_and_disconnect_distinguishes_source_failure(
        profile, tmp_path, monkeypatch, failure, reason):
    from aiteam.hooks import hook_versions

    source, chain, python = source_install(profile, tmp_path, monkeypatch)
    old_version = (chain / hook_versions.CURRENT).read_text(encoding="utf-8").strip()
    old_hook = {"type": "command", "command": install.hook_command("send_event.py", "SessionStart", python=python)}
    if failure == "user-hook-fields":
        old_hook["statusMessage"] = "custom status"
    settings = profile.root / "settings.json"
    write(settings, {"hooks": {"SessionStart": [{"hooks": [VENDOR, old_hook]}]}})
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})
    transact(profile, "connect", "migrate")

    action, phase = "disconnect", "preview"
    operation = "withdraw"
    if failure == "missing-version":
        (chain / hook_versions.VERSIONS / old_version / hook_versions.MANIFEST).unlink()
        source.rename(source.with_name("moved"))
    elif failure == "missing-package-metadata":
        metadata, = Path(os.environ["PYTHONUSERBASE"]).rglob("METADATA")
        metadata.unlink()
    elif failure in ("managed-hook-changed", "managed-group-changed"):
        assert execute(profile, "detach", "prepare", operation).ok
        changed = read(settings)
        groups = changed["hooks"]["SessionStart"]
        if failure == "managed-hook-changed":
            groups[0]["hooks"][1]["command"] = "echo changed-by-user"
        else:
            groups[-1]["hooks"].append(VENDOR)
        write(settings, changed)
        action, phase = "detach", "commit"
    elif failure == "invalid-mcp":
        changed = read(profile.global_config)
        changed["mcpServers"][SERVER]["args"] = ["different"]
        write(profile.global_config, changed)
        source.rename(source.with_name("moved"))
    else:
        if failure == "user-mcp-fields":
            changed = read(profile.global_config)
            changed["mcpServers"][SERVER]["env"] = {"USER_OPTION": "keep"}
            write(profile.global_config, changed)
        action = "detach"
    unchanged = {path: path.read_bytes() for path in (settings, profile.global_config, chain / hook_versions.CURRENT)}
    result = execute(profile, action, phase, operation)
    assert not result.ok and result.reason == reason, result
    assert {path: path.read_bytes() for path in unchanged} == unchanged


def test_detach_without_prior_source_matches_disconnect(profile):
    transact(profile, "connect", "connect")
    assert execute(profile, "detach") == execute(profile, "disconnect")
    transact(profile, "detach", "detach")
    assert not (profile.root / "settings.json").exists()
    assert not profile.global_config.exists()
    assert execute(profile, "status").provider == "none"


# --------------------------------------------------------------------------- hooks Claude Code posts itself


def process_build(target, name):
    """A build whose materials read as those of v1.19.0: every hook in HOOK_SURFACE, a process each."""
    return another_build(target, name, appended="\ndel registrations\n")


def handlers(target):
    return [(event, handler) for event, groups in read(target.root / "settings.json").get("hooks", {}).items()
            for group in groups for handler in group["hooks"]]


def assert_posted_once(target):
    """Every event Claude Code posts is registered once, at the target's address, and by no process."""
    from aiteam.hooks import http_hooks

    posted = [(event, handler["url"]) for event, handler in handlers(target) if handler["type"] == "http"]
    assert sorted(posted) == sorted((event, target.api_url + http_hooks.PATH)
                                    for event, _matcher, _timeout in http_hooks.HTTP_HOOKS)
    processes = [(event, handler["command"]) for event, handler in handlers(target) if handler["type"] == "command"]
    assert not [command for event, command in processes if "post-tool" in command or "deep_review_link" in command]
    assert not {event for event, command in processes if "send_event" in command} & {event for event, _url in posted}


def test_an_update_turns_the_forwarding_processes_into_posts(profile):
    # Given a profile connected by a build that ran a process for every event, and a user's own hook.
    write(profile.root / "settings.json", {"hooks": {"PostToolUse": [{"matcher": "*", "hooks": [VENDOR]}]}})
    older = process_build(profile, "older")
    transact(older, "connect", "connect")
    assert not [handler for _event, handler in handlers(older) if handler["type"] == "http"]
    # When the program moves on, then the service takes another port.
    transact(profile, "connect", "update")
    assert_posted_once(profile)
    moved = profile.model_copy(update={"api_url": "http://127.0.0.1:2"})
    transact(moved, "repair", "moved")
    # Then the events go to the new address only, and leaving takes everything out but the user's hook.
    assert_posted_once(moved)
    assert execute(moved, "status").ok
    transact(moved, "disconnect", "leave")
    assert [handler for _event, handler in handlers(moved)] == [VENDOR]


@pytest.mark.parametrize("ending", ["disconnect", "detach"])
def test_a_source_installs_processes_come_back_when_the_desktop_leaves(profile, tmp_path, monkeypatch, ending):
    # Given a source install of a release that ran a process for every event.
    _source, _chain, python = source_install(profile, tmp_path, monkeypatch)
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})

    def registered(script, arg=""):
        return {"type": "command", "command": install.hook_command(script, arg, python=python), "timeout": 5}

    original = {"hooks": {
        "PostToolUse": [
            {"matcher": "*", "hooks": [registered("send_event.py", "PostToolUse"), VENDOR,
                                       registered("agent_watermark.py", "post-tool")]},
            {"matcher": "mcp__ai-team-os__report_save", "hooks": [registered("deep_review_link.py")]}],
        "Stop": [{"hooks": [registered("send_event.py", "Stop")]}],
    }}
    write(profile.root / "settings.json", original)
    # When the desktop app takes the profile over and is updated once.
    transact(profile, "connect", "take-over")
    assert_posted_once(profile)
    newer = another_build(profile, "newer")
    transact(newer, "connect", "update")
    assert_posted_once(newer)
    # Then leaving restores the source registration, or with detach leaves only the user's hook.
    transact(newer, ending, "leave")
    assert (read(profile.root / "settings.json") == original if ending == "disconnect"
            else [handler for _event, handler in handlers(newer)] == [VENDOR])


def test_connecting_says_when_claude_code_will_not_deliver(profile, monkeypatch):
    from aiteam.hooks import http_hooks

    write(profile.root / "settings.json", {"sandbox": {"enabled": True}})
    for phase in ("prepare", "commit"):
        result = execute(profile, "connect", phase, "connect")
    assert http_hooks.USER_LINES["sandbox"]["zh"].format(host="127.0.0.1") in result.message


@pytest.mark.parametrize("ending", ["disconnect", "detach"])
def test_a_released_time_limit_moves_with_the_release_and_the_users_own_stays(profile, tmp_path, monkeypatch, ending):
    from aiteam.hooks import http_hooks

    # Given a source install of a release that gave each process 5 seconds; the user gave one 61.
    _source, _chain, python = source_install(profile, tmp_path, monkeypatch)
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})
    original = {"hooks": {event: [{"matcher": "*", "hooks": [
        {"type": "command", "command": install.hook_command("send_event.py", event, python=python),
         "timeout": timeout}]}] for event, timeout in (("PreToolUse", 5), ("PostToolUse", 61))}}
    write(profile.root / "settings.json", original)

    def limits(target):
        return {event: handler["timeout"] for event, handler in handlers(target) if handler["type"] == "http"}

    # When the desktop app of that release takes it over, then of this one, and is updated.
    transact(process_build(profile, "older"), "connect", "take-over")
    transact(profile, "connect", "update")
    table = {event: timeout for event, _matcher, timeout in http_hooks.HTTP_HOOKS}
    assert table["PreToolUse"] != 5
    assert limits(profile) == {**table, "PostToolUse": 61}
    newer = another_build(profile, "newer")
    transact(newer, "connect", "again")
    assert limits(newer) == {**table, "PostToolUse": 61}
    # Then leaving puts back what the source install had, or nothing.
    transact(newer, ending, "leave")
    assert (read(profile.root / "settings.json") == original if ending == "disconnect"
            else not (profile.root / "settings.json").exists() or not handlers(newer))


@pytest.mark.parametrize("event", [None, "UserPromptSubmit", "SubagentStart", "PreToolUse", "PostToolUse",
                                   "PermissionDenied", "PreCompact", "PostCompact"])
def test_a_source_install_of_this_release_is_taken_over_and_comes_back(profile, tmp_path, monkeypatch, event):
    # Given what the source installer of this release really registers, whole or (event) down to one entry.
    _source, _chain, python = source_install(profile, tmp_path, monkeypatch)
    write(profile.global_config, {"mcpServers": {SERVER: {
        "command": str(python), "args": ["-m", "aiteam.mcp.server"]}}})
    settings = profile.root / "settings.json"
    with monkeypatch.context() as patch:
        patch.setattr(sys, "executable", str(python))  # the interpreter that install runs on
        assert install.register_settings()
    original = read(settings)
    if event is not None:
        original = {"hooks": {event: original["hooks"][event]}}
        write(settings, original)
    # When the desktop app takes it over, then the events are posted once; leaving puts it back.
    transact(profile, "connect", "take-over")
    assert_posted_once(profile)
    transact(profile, "disconnect", "leave")
    assert read(settings) == original
