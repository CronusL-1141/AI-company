"""Verify a desktop payload against a released source and plugin installation."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.desktop import layout
from aiteam.mcp import codex_hooks
from aiteam.runtime import registry

from .desktop_release_fixture import DEFAULT_TAG, REPOSITORY, ReleasedInstall, archive_release
from .test_packaged_desktop import PAYLOAD, Program, program_workspace

pytestmark = pytest.mark.skipif(not PAYLOAD, reason="set AITEAM_TEST_DESKTOP_PAYLOAD to an unpacked desktop payload")
SERVER = "ai-team-os"
VENDOR_HOOK = {"type": "command", "command": "vendor-hook", "timeout": 11}
VENDOR_MCP = {"command": "vendor-mcp", "args": ["--example"]}
CC_CHAIN = Path("hooks") / SERVER
CODEX_CHAIN = Path("hooks") / "ai-team-os-observer"
command_line = subprocess.list2cmdline if os.name == "nt" else shlex.join


def _json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _contents(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def program(tmp_path, monkeypatch):
    payload = Path(PAYLOAD).resolve(strict=True)
    assert payload.is_dir(), "Use an already unpacked desktop payload"
    with program_workspace(tmp_path, nested=True) as folder:
        sandbox = Path(folder).resolve()
        program = Program(sandbox, monkeypatch, payload)
        program.env.update({
            "APPDATA": str(program.home), "XDG_CONFIG_HOME": str(program.home / "config"),
            "XDG_STATE_HOME": str(program.home / "state"), "XDG_CACHE_HOME": str(program.home / "cache"),
            "AITEAM_CODEX_STATE_DIR": str(program.home / "observer-state"), "PYTHONUTF8": "1",
        })
        program.setup_prefix = program.prefix
        if sys.platform == "darwin":
            *sandbox_command, setup_rules = program.setup_prefix
            program.prefix = [*sandbox_command, setup_rules + " (deny network*)"]
        try:
            yield program
        finally:
            program.close()


@pytest.fixture
def released_install(program):
    return archive_release(program, os.environ.get("AITEAM_TEST_DESKTOP_LEGACY_TAG", DEFAULT_TAG))


def _setup(program, monkeypatch) -> dict:
    build = layout.read_object(layout.selected_version(program.payload) / "build.json")
    # Shared service setup needs to probe its own loopback port, even without starting the API.
    with monkeypatch.context() as setup:
        setup.setattr(program, "prefix", program.setup_prefix)
        result = json.loads(program.run(
            "aiteam-app", "desktop", "setup", "--no-resident", "--application", str(program.shell),
            "--json", seed=True,
        ))
    assert result["ok"] and result["build_id"] == build["build_id"]
    assert layout.selected_version(program.root).name == build["build_id"]
    assert not program.db.exists()
    saved = registry.load(program.db)
    assert saved is None or saved.pid is None
    with socket.socket() as probe:
        probe.settimeout(5)
        with pytest.raises(ConnectionRefusedError):
            probe.connect((paths.API_HOST, program.port))
    print(f"Desktop candidate {build['build_id']} ({build['target']})")
    return build


def _adapter(program, host: str, profile: Path, action: str, *options: str, success=True) -> dict:
    launcher = layout.executable(program.root, "aiteam-app")
    completed = _invoke(program, [str(launcher), "adapter", action, "--host", host, "--root", str(profile),
                                  "--json", *options])
    assert (completed.returncode == 0) is success, (completed.stdout, completed.stderr)
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"adapter {action} exited {completed.returncode} without valid JSON\n"
            f"stdout\n{completed.stdout}\nstderr\n{completed.stderr}"
        ) from exc
    assert result["ok"] is success
    assert (result["host"], Path(result["root"])) == (host, profile)
    return result


def _seed_cc(program, release: ReleasedInstall, profile: Path, *, plugin=False) -> tuple[Path, Path]:
    settings = profile / "settings.json"
    global_mcp = profile / ".claude.json"
    _write_json(settings, {"theme": "dark", "hooks": {"SessionStart": [{"hooks": [VENDOR_HOOK]}]}})
    _write_json(global_mcp, {"mcpServers": {"vendor": VENDOR_MCP}, "projects": {}})
    if plugin:
        manifest = _json(release.source / "plugin/.claude-plugin/plugin.json")
        assert manifest["version"] == release.version
        key = f"{manifest['name']}@fixture-marketplace"
        _write_json(settings, _json(settings) | {"enabledPlugins": {key: True}})
        _write_json(profile / "plugins/installed_plugins.json", {"version": 2, "plugins": {
            key: [{"scope": "user", "version": release.version, "installPath": str(release.source / "plugin")}],
        }})
    release.populate(program, "plugin" if plugin else "cc", profile)
    owner = _json(profile / CC_CHAIN / ".chain-owner.json")
    assert (owner["installed_by"], owner["version"]) == ("plugin" if plugin else "source", release.version)
    if not plugin:
        assert _json(global_mcp)["mcpServers"][SERVER] == {
            "command": str(release.python), "args": ["-m", "aiteam.mcp.server"],
        }
    return settings, global_mcp


def _seed_codex(program, release: ReleasedInstall, profile: Path) -> tuple[Path, Path]:
    hooks = profile / "hooks.json"
    config = profile / "config.toml"
    _write_json(hooks, {"hooks": {"SessionStart": [{"hooks": [VENDOR_HOOK]}]}})
    config.write_text(
        'approval_policy = "on-request"\n\n[mcp_servers.vendor]\ncommand = "vendor-mcp"\n', encoding="utf-8",
    )
    release.populate(program, "codex", profile)
    old_server = _toml(config)["mcp_servers"][SERVER]
    assert old_server["url"] == program.url + "/mcp/"
    old_helper = shlex.split(old_server["http_headers_helper"])
    assert old_helper[:2] == [str(release.python), str(profile / "bin/aiteam-http-headers.py")]
    assert (profile / "bin/aiteam-http-headers.py").read_bytes() == (
        release.source / "src/aiteam/mcp/http_headers.py"
    ).read_bytes()
    return hooks, config


def _invoke(program, command: list[str], payload: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*program.prefix, *command], input=payload, env=program.env, cwd=program.work,
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )


def _observe_cc(program, settings: Path, global_mcp: Path, build: dict):
    profile = settings.parent
    state = _adapter(program, "cc", profile, "status")
    assert (state["provider"], state["transport"], state["hook_version"]) == (
        "package", "stdio", build["hook_releases"]["cc"],
    )
    current = _json(settings)
    assert current["theme"] == "dark"
    # The released Claude installer appends its handlers to this same group.
    assert current["hooks"]["SessionStart"][0]["hooks"][0] == VENDOR_HOOK
    servers = _json(global_mcp)["mcpServers"]
    assert servers == {"vendor": VENDOR_MCP, SERVER: {
        "command": str(layout.executable(program.root, "aiteam")), "args": ["mcp"],
    }}
    assert _json(global_mcp)["projects"] == {}
    assert build["version"] in program.run("aiteam", "--version")

    script = profile / CC_CHAIN / "send_event.py"
    command, actual = program.registered_hook("cc", current, script, "SessionStart")
    assert (actual.returncode, actual.stdout, actual.stderr) == (0, "", "")
    return command


def _observe_codex(program, hooks: Path, config: Path, build: dict, old_config: dict):
    profile = hooks.parent
    state = _adapter(program, "codex", profile, "status")
    assert (state["provider"], state["transport"], state["hook_version"]) == (
        "package", "http", build["hook_releases"]["codex"],
    )
    current = _json(hooks)
    assert current["hooks"]["SessionStart"][0]["hooks"] == [VENDOR_HOOK]
    config_doc = _toml(config)
    assert config_doc["approval_policy"] == old_config["approval_policy"]
    assert config_doc["mcp_servers"]["vendor"] == old_config["mcp_servers"]["vendor"]
    server = config_doc["mcp_servers"][SERVER]
    interpreter = layout.executable(program.root, "aiteam-host")
    assert server == (old_config["mcp_servers"][SERVER] | {
        "http_headers_helper": command_line([str(interpreter), "http-headers", "--api-url", program.url]),
    })

    # Codex calls the service at these events, over the connection above. No service runs here to answer it.
    shipped = _json(REPOSITORY / "plugin/harness/codex/hooks.json")["hooks"]
    for event in codex_hooks.EVENTS:
        assert current["hooks"][event] == shipped[event]
    # A session's start still runs a command.
    script = profile / CODEX_CHAIN / "session_bootstrap_codex.py"
    start = json.dumps({"session_id": "fixture", "cwd": str(program.work), "source": "startup"})
    _, actual = program.registered_hook("codex", current, script, "SessionStart", start, names_event=False)
    assert actual.returncode == 0, actual.stderr
    assert json.loads(actual.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    # A session opened before the calls goes on running the command of its tool events.
    script = profile / CODEX_CHAIN / "send_event_codex.py"
    actual = _invoke(program, [str(interpreter), "hook", "codex", str(script), "PreToolUse"],
                     '{"tool_name":"update_plan"}')
    assert (actual.returncode, actual.stdout) == (0, ""), actual.stderr
    assert "inert_dropped" in actual.stderr


def _disconnect_without_source(program, release: ReleasedInstall, host: str, profile: Path) -> None:
    assert _adapter(program, host, profile, "connect")["changed"]
    saved = _contents(profile)
    moved = release.source.rename(release.source.with_name("移走的检出"))
    try:
        outcome = _adapter(program, host, profile, "disconnect")
        assert outcome["skipped"] and not outcome["changed"]
        assert outcome["reason"] == f"{host}_prior_source_missing"
        assert str(profile) in outcome["message"] and str(release.source) in outcome["message"]
        preview = _adapter(program, host, profile, "disconnect", "--no-restore-source", "--dry-run")
        assert preview["changed"] and _contents(profile) == saved
        changed = _adapter(program, host, profile, "disconnect", "--no-restore-source")
        assert changed["changed"] and not changed["skipped"]
        assert not release.source.exists()
        print(host, "missing checkout skipped, explicitly disconnected without restoring the source")
    finally:
        moved.rename(release.source)


def test_released_claude_install_connects_only_selected_root_and_restores_source(
    program, released_install, monkeypatch,
):
    release = released_install
    selected, unselected, plugin = (program.home / name for name in ("Claude 选中", "Claude 其他", "Claude 插件"))
    settings, global_mcp = _seed_cc(program, release, selected)
    _seed_cc(program, release, unselected)
    _seed_cc(program, release, plugin, plugin=True)
    before = _json(settings), _json(global_mcp)
    pointer = (selected / CC_CHAIN / "CURRENT").read_bytes()
    owner = _json(selected / CC_CHAIN / ".chain-owner.json")
    untouched, installed_plugin = _contents(unselected), _contents(plugin)
    build = _setup(program, monkeypatch)

    blocked = _adapter(program, "cc", plugin, "connect", success=False)
    assert blocked["reason"] == "plugin_conflict"
    assert _contents(plugin) == installed_plugin
    if os.name == "posix":
        release.python.unlink()
        blocked = _adapter(program, "cc", selected, "connect", success=False)
        assert blocked["reason"] == "hook_conflict"
        assert (_json(settings), _json(global_mcp)) == before
        assert (selected / CC_CHAIN / "CURRENT").read_bytes() == pointer
        release.python.symlink_to(Path(sys.executable).resolve())

    original_files = _contents(selected)
    assert _adapter(program, "cc", selected, "connect", "--dry-run")["ok"]
    assert _contents(selected) == original_files
    assert _adapter(program, "cc", selected, "connect")["changed"]
    command = _observe_cc(program, settings, global_mcp, build)
    assert (selected / CC_CHAIN / "CURRENT").read_bytes() != pointer
    assert _contents(unselected) == untouched
    assert _contents(plugin) == installed_plugin

    # A changed managed command cannot be withdrawn over a user's edit.
    original = settings.read_bytes()
    changed = _json(settings)
    handler = next(handler for group in changed["hooks"]["SessionStart"] for handler in group["hooks"]
                   if handler.get("command") == command)
    handler["command"] += " --user-edited"
    _write_json(settings, changed)
    snapshot = _contents(selected)
    blocked = _adapter(program, "cc", selected, "disconnect", success=False)
    assert blocked["reason"] == "hook_conflict"
    assert _contents(selected) == snapshot
    settings.write_bytes(original)

    # Keep unrelated edits made after connecting while restoring the old registration.
    after = _json(settings) | {"theme": "light"}
    _write_json(settings, after)
    assert _adapter(program, "cc", selected, "disconnect")["changed"]
    assert (_json(settings), _json(global_mcp)) == (before[0] | {"theme": "light"}, before[1])
    assert (selected / CC_CHAIN / "CURRENT").read_bytes() == pointer
    restored = _json(selected / CC_CHAIN / ".chain-owner.json")
    assert {key: restored[key] for key in ("installed_by", "baseline", "version")} == {
        key: owner[key] for key in ("installed_by", "baseline", "version")
    }
    assert _adapter(program, "cc", selected, "status")["provider"] == "source"
    _disconnect_without_source(program, release, "cc", selected)
    assert _json(global_mcp)["mcpServers"] == {"vendor": VENDOR_MCP}
    assert _json(settings)["hooks"]["SessionStart"][0]["hooks"] == [VENDOR_HOOK]
    assert _json(settings)["theme"] == "light"
    assert _adapter(program, "cc", selected, "status")["provider"] == "none"
    assert _contents(unselected) == untouched
    assert _contents(plugin) == installed_plugin
    assert not program.db.exists()


@pytest.mark.skipif(os.name != "posix", reason="the released Codex HTTP installer supports POSIX")
def test_released_codex_http_install_connects_and_restores_previous_registrations(
    program, released_install, monkeypatch,
):
    release = released_install
    selected, unselected = program.home / "Codex 选中", program.home / "Codex 其他"
    hooks, config = _seed_codex(program, release, selected)
    _seed_codex(program, release, unselected)
    before = _json(hooks), _toml(config)
    pointer = (selected / CODEX_CHAIN / "CURRENT").read_bytes()
    helper = selected / "bin/aiteam-http-headers.py"
    helper_bytes = helper.read_bytes()
    untouched = _contents(unselected)
    build = _setup(program, monkeypatch)

    original_files = _contents(selected)
    assert _adapter(program, "codex", selected, "connect", "--dry-run")["ok"]
    assert _contents(selected) == original_files
    assert _adapter(program, "codex", selected, "connect")["changed"]
    _observe_codex(program, hooks, config, build, before[1])
    assert (selected / CODEX_CHAIN / "CURRENT").read_bytes() != pointer
    assert helper.read_bytes() == helper_bytes
    assert _contents(unselected) == untouched

    assert _adapter(program, "codex", selected, "disconnect")["changed"]
    assert (_json(hooks), _toml(config)) == before
    assert (selected / CODEX_CHAIN / "CURRENT").read_bytes() == pointer
    assert helper.read_bytes() == helper_bytes
    assert _adapter(program, "codex", selected, "status")["provider"] == "source"
    _disconnect_without_source(program, release, "codex", selected)
    assert _toml(config)["mcp_servers"] == {"vendor": {"command": "vendor-mcp"}}
    assert _json(hooks)["hooks"]["SessionStart"][0]["hooks"] == [VENDOR_HOOK]
    assert _contents(unselected) == untouched
    assert not program.db.exists()
