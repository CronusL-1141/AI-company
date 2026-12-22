"""Codex desktop transactions through the single-root adapter entry."""

from __future__ import annotations

import io
import json
import os
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from aiteam.desktop import layout
from aiteam.types import AdapterTarget

ROOT = Path(__file__).resolve().parents[3]
MATERIALS = [
    "pyproject.toml",
    "scripts/codex_adapter.py",
    "scripts/codex_runtime.py",
    "src/aiteam/session_env.py",
    "src/aiteam/mcp/http_headers.py",
    "src/aiteam/hooks/entry_stub.py",
    "src/aiteam/hooks/hook_core.py",
    "src/aiteam/hooks/hook_versions.py",
    "src/aiteam/hooks/http_hooks.py",
    "src/aiteam/hooks/managed_paths.py",
    "src/aiteam/services/codex_receipt.py",
    "src/aiteam/services/codex_release.py",
    "plugin/harness/codex",
]


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AdapterTarget:
    for name in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
                 "AITEAM_DB_PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    root = tmp_path / "指定 配置"
    root.mkdir()
    program = tmp_path / "安装 程序"
    version = program / "versions" / "one"
    materials = version / "materials"
    for item in MATERIALS:
        source, destination = ROOT / item, materials / item
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(source, destination)
    policy = runpy.run_path(str(materials / "scripts/codex_adapter.py"), run_name="_aiteam_desktop_codex_policy")
    release = policy["hook_release"](materials)
    (version / "build.json").write_text(json.dumps({"hook_releases": {"codex": release.name}}), encoding="utf-8")
    (program / "CURRENT").write_text("one\n", encoding="ascii")
    launcher = layout.executable(program, "aiteam-host")
    launcher.write_bytes(b"fixture launcher; do not execute\n")
    launcher.chmod(0o700)
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    return AdapterTarget(host="codex", root=root, program_root=program, version_dir=version,
                         api_url=f"http://127.0.0.1:{port}", hooks_only=os.name == "nt")


def _apply(target: AdapterTarget, action: str, operation: str) -> None:
    from aiteam.desktop.codex_adapter import execute

    for phase in ("prepare", "commit", "finish"):
        result = execute(target, action, phase, operation)
        assert result.ok, (phase, result.reason, result.message)


@pytest.mark.parametrize("action", ["disconnect", "detach"])
def test_package_connect_disconnect_leaves_other_root_and_trust_alone(target: AdapterTarget, action: str) -> None:
    # Given two physical roots with similarly named profiles and an existing trust table.
    from aiteam.desktop.codex_adapter import execute
    from aiteam.hooks.hook_versions import command_args

    trust = '[hooks.state."other"]\ntrusted_hash = "sha256:original"\n'
    config = target.root / "config.toml"
    config.write_text("# 用户注释\n" + trust, encoding="utf-8")
    other = target.root.with_name("另一个 配置")
    other.mkdir()
    (other / "config.toml").write_text(trust, encoding="utf-8")

    # When the selected root is prepared, then committed and disconnected.
    preview = execute(target, "connect")
    assert preview.ok and preview.changed, (preview.reason, preview.message)
    assert not (target.root / "hooks.json").exists()
    assert execute(target, "connect", "prepare", "connect").ok
    assert not (target.root / "hooks.json").exists()
    assert config.read_text(encoding="utf-8") == "# 用户注释\n" + trust
    _apply(target, "connect", "connect")

    # Then the original hook argv uses the stable executable and only this root was affected.
    registered = json.loads((target.root / "hooks.json").read_text(encoding="utf-8"))
    command = registered["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    args = command_args(command)
    assert args[:3] == [str(layout.executable(target.program_root, "aiteam-host")), "hook", "codex"]
    assert Path(args[3]).parent == target.root / "hooks" / "ai-team-os-observer"
    assert "/versions/" not in command
    if not target.hooks_only:
        server = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["ai-team-os"]
        assert server["url"] == target.api_url + "/mcp/"
        assert command_args(server["http_headers_helper"]) == [
            str(layout.executable(target.program_root, "aiteam-host")), "http-headers",
            "--api-url", target.api_url,
        ]
    assert trust in config.read_text(encoding="utf-8")
    assert execute(target, "status").provider == "package"

    _apply(target, action, "disconnect")
    assert not (target.root / "hooks.json").exists() or not json.loads(
        (target.root / "hooks.json").read_text(encoding="utf-8")
    )["hooks"]
    assert trust in config.read_text(encoding="utf-8")
    assert "ai-team-os" not in tomllib.loads(config.read_text(encoding="utf-8")).get("mcp_servers", {})
    assert (other / "config.toml").read_text(encoding="utf-8") == trust
    assert list(other.iterdir()) == [other / "config.toml"]


def _old_install(target: AdapterTarget, *, hooks_only: bool, source: Path = ROOT,
                 python: Path = Path(sys.executable)) -> dict:
    """Install using the source transaction's public no-service entry points."""
    adapter = runpy.run_path(str(ROOT / "scripts/codex_adapter.py"))
    options = {"api_url": target.api_url, "hooks_only": hooks_only}
    preview = adapter["preview_update"](source, target.root, python, **options)
    adapter["apply_update"](source, target.root, python, expected_preview=preview, **options)
    return adapter


def _hooks(target: AdapterTarget) -> dict:
    return json.loads((target.root / "hooks.json").read_text(encoding="utf-8"))


def _write_hooks(target: AdapterTarget, document: dict) -> None:
    (target.root / "hooks.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def test_legacy_stdio_rewraps_original_slot_and_restores_the_previous_source(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    config = target.root / "config.toml"
    original = '[mcp_servers.ai-team-os]\ncommand = "legacy-stdio"\nargs = ["--old"]\n'
    config.write_text(original, encoding="utf-8")
    _old_install(target, hooks_only=True)
    registrations = _hooks(target)
    groups = registrations["hooks"]["SessionStart"]
    source_command = groups[0]["hooks"][0]["command"]
    third_party = {"type": "command", "command": "user-after", "timeout": 19}
    groups[0]["hooks"].append(third_party)
    groups[0]["matcher"] = "user-choice"
    groups.append({"hooks": [{"type": "command", "command": "group-after"}]})
    _write_hooks(target, registrations)

    result = execute(target, "connect", "prepare", "convert")
    assert result.ok and result.transport == "stdio", result.message
    edited = _hooks(target)
    edited["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 31
    _write_hooks(target, edited)
    _apply(target, "connect", "convert")

    now = _hooks(target)["hooks"]["SessionStart"]
    assert now[0]["hooks"][0]["command"] != source_command
    assert now[0]["hooks"][0]["timeout"] == 31
    assert now[0]["hooks"][-1] == third_party
    assert now[0]["matcher"] == "user-choice"
    assert now[1] == groups[1]
    assert config.read_text(encoding="utf-8") == original
    _apply(target, "disconnect", "restore")
    assert _hooks(target) == edited
    assert config.read_text(encoding="utf-8") == original
    assert execute(target, "status").provider == "source"


def test_foreign_or_direct_execute_helper_refuses_before_any_write(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    target = target.model_copy(update={"hooks_only": False})
    config = target.root / "config.toml"
    original = (f'[mcp_servers.ai-team-os]\nurl = "{target.api_url}/mcp/"\n'
                'http_headers_helper = "/user/helper"\nhttp_headers_helper_env_vars = []\n')
    config.write_text(original, encoding="utf-8")
    result = execute(target, "connect", "prepare", "unverified")
    assert not result.ok and result.reason == "codex_http_helper_unverified"
    assert list(target.root.iterdir()) == [config]
    assert config.read_text(encoding="utf-8") == original
    assert not (target.program_root / "profiles").exists()


def test_legacy_http_helper_and_toml_comments_survive_package_round_trip(target: AdapterTarget) -> None:
    if os.name == "nt":
        pytest.skip("Existing full source HTTP installation is POSIX-only")
    from aiteam.desktop.codex_adapter import execute

    config = target.root / "config.toml"
    trust = '[hooks.state."fixture"]\ntrusted_hash = "sha256:keep"  \n'
    config.write_text(trust, encoding="utf-8")
    _old_install(target, hooks_only=False)
    source_config = config.read_text(encoding="utf-8")
    source_config = source_config.replace("startup_timeout_sec = 45", "startup_timeout_sec = 45  # 用户超时")
    source_config = source_config.replace("http_headers_helper = ", "  http_headers_helper = ")
    config.write_text(source_config + "# 用户尾注\n", encoding="utf-8")
    _apply(target, "connect", "http-package")
    package_config = config.read_text(encoding="utf-8")
    assert trust in package_config
    assert "# 用户超时" in package_config and "# 用户尾注" in package_config
    assert 'http-headers --api-url' in package_config
    assert execute(target, "status").transport == "http"
    _apply(target, "disconnect", "http-source")
    assert config.read_text(encoding="utf-8") == source_config + "# 用户尾注\n"


def test_third_party_group_added_after_connect_blocks_moving_its_slot(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    _apply(target, "connect", "connect")
    document = _hooks(target)
    document["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": "later"}]})
    _write_hooks(target, document)
    result = execute(target, "disconnect", "prepare", "disconnect")
    assert not result.ok and result.reason == "codex_slot_conflict"
    assert _hooks(target) == document


def test_external_edit_of_managed_command_is_kept_when_commit_or_undo_is_retried(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    _old_install(target, hooks_only=True)
    before = _hooks(target)
    assert execute(target, "connect", "prepare", "edit").ok
    before["hooks"]["SessionStart"][0]["hooks"][0]["command"] = "user-replaced-command"
    _write_hooks(target, before)
    for phase in ("commit", "undo"):
        result = execute(target, "connect", phase, "edit")
        assert not result.ok and result.reason == "codex_slot_conflict"
        assert _hooks(target) == before
    assert execute(target, "connect", "undo", "another-operation").reason == "codex_operation_pending"


@pytest.mark.parametrize("action", ["connect", "detach"])
@pytest.mark.parametrize("resume", ["commit", "undo"])
def test_recovery_after_a_process_stops_between_registration_and_completion(
    target: AdapterTarget, source_install: tuple[Path, Path], action: str, resume: str,
) -> None:
    from aiteam.desktop.codex_adapter import execute

    if action == "detach":
        source, python = source_install
        _old_install(target, hooks_only=target.hooks_only, source=source, python=python)
        _apply(target, "connect", "migrate")
        python.unlink()
    operation = "stopped"
    assert execute(target, action, "prepare", operation).ok
    command = """
import os
import sys
from aiteam.desktop.codex_adapter import execute
from aiteam.services import managed_paths
from aiteam.types import AdapterTarget
target = AdapterTarget.model_validate_json(sys.argv[1])
write = managed_paths.write_bytes
def interrupted(root, path, content, **kwargs):
    write(root, path, content, **kwargs)
    if path == target.root / "hooks.json":
        os._exit(87)
managed_paths.write_bytes = interrupted
result = execute(target, sys.argv[2], "commit", sys.argv[3])
print(result.reason, result.message)
"""
    stopped = subprocess.run([sys.executable, "-c", command, target.model_dump_json(), action, operation],
                             env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True,
                             text=True, check=False)
    assert stopped.returncode == 87, stopped.stdout + stopped.stderr
    assert execute(target, "status").reason == "codex_operation_pending"
    assert execute(target, action, resume, operation).ok
    assert execute(target, action, resume, operation).ok
    assert execute(target, action, "finish", operation).ok
    connected = (action == "connect") == (resume == "commit")
    assert bool(_hooks(target)["hooks"]) == connected
    status = execute(target, "status")
    assert status.ok and status.provider == ("package" if connected else "none")
    assert status.transport == ("http" if connected and not target.hooks_only else "none")


def test_windows_package_hook_encoding_round_trips_without_posix_split() -> None:
    from aiteam.hooks.hook_versions import command_args, command_line
    from aiteam.services.codex_release import handler_command, hook_operand

    args = [r"C:\程序 路径\aiteam-host.exe", "hook", "codex",
            r"D:\用户 配置\hooks\ai-team-os-observer\send_event_codex.py", "SessionStart"]
    command = command_line(args, windows=True)
    handler = {"command": "other-platform", "commandWindows": command}
    parsed = command_args(handler_command(handler, windows=True), windows=True)
    assert parsed == args
    assert str(hook_operand(parsed, windows=True)) == args[3]


def test_selecting_a_build_without_matching_hook_materials_keeps_the_profile(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    (target.version_dir / "build.json").write_text('{"hook_releases": {"codex": "different"}}', encoding="utf-8")
    result = execute(target, "connect", "prepare", "different-build")
    assert not result.ok and result.reason == "codex_build_hook_missing", result.message
    assert not list(target.root.iterdir())


def test_package_registration_executes_the_distributed_hook_with_equivalent_argv(
    target: AdapterTarget, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from aiteam.desktop.hooks import run_hook
    from aiteam.hooks.hook_versions import command_args

    _apply(target, "connect", "package")
    command = _hooks(target)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    launcher, action, host, script, event = command_args(command)
    assert [launcher, action, host, event] == [
        str(layout.executable(target.program_root, "aiteam-host")), "hook", "codex", "PreToolUse",
    ]
    state_dir = tmp_path / "观测 状态"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setenv("AITEAM_API_URL", target.api_url)
    payload = b'{"tool_name":"update_plan","session_id":"fixture"}'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    build = json.loads((target.version_dir / "build.json").read_text(encoding="utf-8"))
    assert run_hook(host, Path(script), [event], build["hook_releases"]["codex"]) == 0
    with sqlite3.connect(state_dir / "ai-team-os/codex/hook-counts.sqlite3") as db:
        assert db.execute("SELECT event, session_id, status FROM invocations").fetchall() == [
            ("PreToolUse", "fixture", "inert_dropped"),
        ]


def test_strict_installed_hook_check_and_trust_read_actual_package_registration(
    target: AdapterTarget, capsys: pytest.CaptureFixture,
) -> None:
    from aiteam.services.notices.detectors.codex_trust import _trust_state

    _apply(target, "connect", "package")
    tool = runpy.run_path(str(ROOT / "scripts/check_codex_installed_hooks.py"))
    argv = ["--codex-home", str(target.root), "--repo-root", str(target.materials), "--strict"]
    assert tool["main"](argv) == 0, capsys.readouterr().out
    capsys.readouterr()
    document = _hooks(target)
    config = (target.root / "config.toml").read_bytes() if (target.root / "config.toml").is_file() else b""
    assert _trust_state(target.root, tomllib.loads(config.decode()), document) == "untrusted"
    document["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "not-the-package"
    _write_hooks(target, document)
    assert tool["main"](argv) == 1
    assert "缺少预期的 Codex 桌面固定入口注册" in capsys.readouterr().out
    config_path = target.root / "config.toml"
    assert (config_path.read_bytes() if config_path.is_file() else b"") == config


def test_strict_installed_hook_check_uses_package_receipt_for_orca_home(
    target: AdapterTarget, capsys: pytest.CaptureFixture,
) -> None:
    default = Path.home() / ".codex"
    default.mkdir(parents=True)
    package_target = target.model_copy(update={"root": default})
    _apply(package_target, "connect", "package-for-orca")
    account = Path.home() / "Library/Application Support/orca/codex-accounts/account-1/home"
    account.mkdir(parents=True)
    manifest = account / "hooks.json"
    manifest.write_bytes(b'{"hooks": {}}\n')

    tool = runpy.run_path(str(ROOT / "scripts/check_codex_installed_hooks.py"))
    argv = ["--codex-home", str(account), "--repo-root", str(target.materials), "--strict"]
    assert tool["main"](argv) == 0, capsys.readouterr().out
    assert str(default / "hooks.json") in capsys.readouterr().out
    assert manifest.read_bytes() == b'{"hooks": {}}\n'


def test_repair_recreates_a_missing_stub_without_taking_user_modified_bytes(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    _apply(target, "connect", "connect")
    stub = target.root / "hooks/ai-team-os-observer/send_event_codex.py"
    installed = stub.read_bytes()
    stub.unlink()
    assert not execute(target, "status").ok
    _apply(target, "repair", "repair")
    assert stub.read_bytes() == installed
    assert execute(target, "status").ok

    stub.write_bytes(b"user owns these bytes\n")
    denied = execute(target, "repair", "prepare", "user-bytes")
    assert not denied.ok
    assert stub.read_bytes() == b"user owns these bytes\n"


def test_package_update_keeps_registrations_byte_identical(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute

    _apply(target, "connect", "first-build")
    initial = (target.root / "hooks.json").read_bytes()
    first = execute(target, "status").hook_version
    second = target.version_dir.with_name("two")
    shutil.copytree(target.version_dir, second)
    materials = second / "materials"
    hook = materials / "plugin/harness/codex/hooks/send_event_codex.py"
    with hook.open("ab") as file:
        file.write(b"\n# Second build fixture\n")
    policy = runpy.run_path(str(materials / "scripts/codex_adapter.py"), run_name="_aiteam_desktop_codex_policy")
    release = policy["hook_release"](materials)
    (second / "build.json").write_text(json.dumps({"hook_releases": {"codex": release.name}}), encoding="utf-8")
    updated = target.model_copy(update={"version_dir": second})
    _apply(updated, "connect", "second-build")
    assert (target.root / "hooks.json").read_bytes() == initial
    assert execute(updated, "status").hook_version == release.name != first
    _apply(updated, "disconnect", "second-build-detach")
    assert execute(updated, "status").provider == "none"


def test_flat_source_files_return_after_package_is_disconnected(target: AdapterTarget) -> None:
    from aiteam.hooks import hook_versions

    _old_install(target, hooks_only=True)
    original_hooks = _hooks(target)
    observer = target.root / "hooks/ai-team-os-observer"
    receipt_path = observer / ".aiteam-codex-install.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    version = (observer / "CURRENT").read_text(encoding="ascii").strip()
    originals = {name: (observer / "versions" / version / name).read_bytes() for name in receipt["files"]}
    for name, content in originals.items():
        (observer / name).write_bytes(content)
    (observer / "CURRENT").unlink()
    receipt.pop("hook_version")
    receipt.pop("previous_hook_version")
    receipt["sha256"] = {name: hook_versions.sha256(content) for name, content in originals.items()}
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    _apply(target, "connect", "from-flat")
    assert all(hook_versions.stub_at(target.root, observer / name) for name in originals)
    _apply(target, "disconnect", "back-to-flat")
    assert not (observer / "CURRENT").exists()
    assert _hooks(target) == original_hooks
    assert {name: (observer / name).read_bytes() for name in originals} == originals


@pytest.fixture
def source_install(target: AdapterTarget) -> tuple[Path, Path]:
    source = target.root.with_name("原源码")
    shutil.copytree(target.materials, source)
    python = source.with_name("原解释器") / Path(sys.executable).name
    python.parent.mkdir()
    shutil.copyfile(sys.executable, python)
    python.chmod(0o700)
    return source, python


@pytest.mark.parametrize("unavailable", ["checkout", "python"])
def test_detach_leaves_no_source_registration_when_source_is_unavailable(
    target: AdapterTarget, source_install: tuple[Path, Path], unavailable: str,
) -> None:
    from aiteam.desktop.codex_adapter import execute

    source, python = source_install
    config = target.root / "config.toml"
    trust = '[hooks.state."ours"]\ntrusted_hash = "sha256:original"\n'
    unrelated = '[mcp_servers.user-tool]\ncommand = "their-tool"\n'
    config.write_text(trust + "\n" + unrelated, encoding="utf-8")
    _old_install(target, hooks_only=target.hooks_only, source=source, python=python)
    _apply(target, "connect", "connect")
    manifest = target.root / "hooks.json"
    receipt = target.root / "hooks/ai-team-os-observer/.aiteam-codex-install.json"
    files = (config, manifest, receipt)
    registered = [file.read_bytes() for file in files]
    missing = source if unavailable == "checkout" else python
    missing.rename(missing.with_name("已搬走"))

    denied = [execute(target, "disconnect", phase, "restore") for phase in ("preview", "prepare")]
    assert all(not result.ok and result.reason == "codex_prior_source_missing" for result in denied)
    preview = execute(target, "detach")
    assert preview.ok and preview.changed, (preview.reason, preview.message)
    assert all(str(missing) in result.message for result in denied)
    assert preview.provider == "none" and preview.transport == "none"
    assert any("源码" in text for text in preview.kept)
    assert execute(target, "detach", "prepare", "remove").ok
    assert [file.read_bytes() for file in files] == registered

    assert execute(target, "detach", "commit", "remove").ok
    assert not _hooks(target)["hooks"]
    assert not receipt.exists()
    remaining = config.read_text(encoding="utf-8")
    assert trust in remaining and unrelated in remaining
    assert "ai-team-os" not in tomllib.loads(remaining)["mcp_servers"]

    assert execute(target, "detach", "undo", "remove").ok
    assert execute(target, "detach", "finish", "remove").ok
    assert tomllib.loads(config.read_text(encoding="utf-8")) == tomllib.loads(registered[0].decode())
    assert _hooks(target) == json.loads(registered[1])
    assert receipt.read_bytes() == registered[2]
    assert execute(target, "status").provider == "package"
    _apply(target, "detach", "retry-remove")
    assert execute(target, "status").provider == "none"


@pytest.mark.parametrize("party_position", ["before", "after"])
def test_detach_preserves_third_party_hook_slots_and_unmanaged_stdio(
    target: AdapterTarget, source_install: tuple[Path, Path], party_position: str,
) -> None:
    from aiteam.desktop.codex_adapter import execute

    source, python = source_install
    config = target.root / "config.toml"
    original = ('[mcp_servers.ai-team-os]\ncommand = "legacy-stdio"\nargs = ["--old"]\n'
                '[hooks.state."fixture"]\ntrusted_hash = "sha256:keep"\n')
    config.write_text(original, encoding="utf-8")
    _old_install(target, hooks_only=True, source=source, python=python)
    document = _hooks(target)
    group = document["hooks"]["SessionStart"][0]
    third_party = {"type": "command", "command": "user-tool", "timeout": 17}
    index = 0 if party_position == "before" else len(group["hooks"])
    group["hooks"].insert(index, third_party)
    group["matcher"] = "user-scope"
    _write_hooks(target, document)
    _apply(target, "connect", "migrate")
    before = _hooks(target)
    python.unlink()

    if party_position == "before":
        _apply(target, "detach", "keep-stdio")
        assert _hooks(target)["hooks"] == {
            "SessionStart": [{"hooks": [third_party], "matcher": "user-scope"}],
        }
        assert execute(target, "status").transport == "stdio"
    else:
        refused = execute(target, "detach", "prepare", "unsafe")
        assert not refused.ok and refused.reason == "codex_slot_conflict"
        assert _hooks(target) == before
    assert config.read_text(encoding="utf-8") == original


def test_missing_source_does_not_hide_an_edited_registration(
    target: AdapterTarget, source_install: tuple[Path, Path],
) -> None:
    from aiteam.desktop.codex_adapter import execute

    source, python = source_install
    _old_install(target, hooks_only=True, source=source, python=python)
    _apply(target, "connect", "migrate")
    assert execute(target, "disconnect", "prepare", "restore").ok
    python.unlink()
    before = _hooks(target)
    assert execute(target, "disconnect", "commit", "restore").reason == "codex_prior_source_missing"
    assert _hooks(target) == before
    before["hooks"]["SessionStart"][0]["hooks"][0]["command"] = "user-replaced-command"
    _write_hooks(target, before)
    assert execute(target, "disconnect", "commit", "restore").reason == "codex_slot_conflict"
    assert _hooks(target) == before


@pytest.mark.skipif(os.name == "nt", reason="Existing full source HTTP installation is POSIX-only")
def test_detach_preserves_preexisting_fields_in_source_mcp_table(
    target: AdapterTarget, source_install: tuple[Path, Path],
) -> None:
    source, python = source_install
    config = target.root / "config.toml"
    original = (f'[mcp_servers.ai-team-os]\nurl = "{target.api_url}/mcp/"  # user URL\n'
                'startup_timeout_sec = 23\nenabled = true\n')
    config.write_text(original, encoding="utf-8")
    _old_install(target, hooks_only=False, source=source, python=python)
    _apply(target, "connect", "migrate")
    python.unlink()
    _apply(target, "detach", "keep-user-mcp")
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.skipif(os.name == "nt", reason="Existing full source HTTP installation is POSIX-only")
def test_missing_source_does_not_hide_an_edited_mcp_address(
    target: AdapterTarget, source_install: tuple[Path, Path],
) -> None:
    from aiteam.desktop.codex_adapter import execute

    source, python = source_install
    _old_install(target, hooks_only=False, source=source, python=python)
    _apply(target, "connect", "migrate")
    python.unlink()
    config = target.root / "config.toml"
    changed = config.read_text(encoding="utf-8").replace("/mcp/", "/custom/")
    config.write_text(changed, encoding="utf-8")
    before = _hooks(target)
    for action in ("disconnect", "detach"):
        refused = execute(target, action, "prepare", "address-changed")
        assert not refused.ok and refused.reason == "codex_recovery_conflict"
    assert config.read_text(encoding="utf-8") == changed
    assert _hooks(target) == before


@pytest.mark.parametrize("action", ["disconnect", "detach"])
def test_disconnect_keeps_a_program_that_the_preserved_stdio_entry_expects(
    target: AdapterTarget, action: str,
) -> None:
    from aiteam.desktop.codex_adapter import execute

    launcher = layout.executable(target.program_root, "aiteam-host")
    config = target.root / "config.toml"
    original = f'[mcp_servers.ai-team-os]\ncommand = {json.dumps(str(launcher), ensure_ascii=False)}\n'
    config.write_text(original, encoding="utf-8")
    _apply(target, "connect", "connect")
    before = _hooks(target)
    detached = execute(target, action, "prepare", "still-used")
    assert not detached.ok and detached.reason == "codex_program_referenced"
    assert _hooks(target) == before
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("language, program", [("zh", "原桌面程序"), ("en", "original desktop application")])
def test_copy_notice_offers_the_correct_repair_for_either_installation(language: str, program: str) -> None:
    from aiteam.services.notices.catalog import CATALOG, render_entry

    rendered = render_entry(CATALOG["codex_copy_stale"], variant="missing", language=language, host="codex",
                            params={"n": 1}, entrypoint="cli")
    assert program in rendered.model
    assert "update_codex_adapter" in rendered.model


def test_legacy_mirror_with_an_old_script_basename_blocks_duplicate_registration(target: AdapterTarget) -> None:
    from aiteam.desktop.codex_adapter import execute
    from aiteam.hooks.hook_versions import command_line

    old_hook = target.root / "hooks/ai-team-os/send_event.py"
    old_hook.parent.mkdir(parents=True)
    old_hook.write_bytes(b"# legacy mirror fixture\n")
    command = command_line([sys.executable, str(old_hook), "SessionStart"])
    before = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}
    _write_hooks(target, before)
    blocked = execute(target, "connect", "prepare", "legacy-mirror")
    assert not blocked.ok and blocked.reason == "codex_legacy_hook"
    assert _hooks(target) == before
    assert old_hook.read_bytes() == b"# legacy mirror fixture\n"
    assert not (target.root / "hooks/ai-team-os-observer").exists()
