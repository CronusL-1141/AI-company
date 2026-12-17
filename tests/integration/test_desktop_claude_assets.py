"""Claude Code needs its commands and templates even on a desktop-only installation."""

import shutil

import pytest
from typer.testing import CliRunner

from aiteam import runtime
from aiteam.cli.app import app
from aiteam.desktop import adapter_state, adapters, maintenance, removal_processes
from aiteam.types import RuntimeStatus
from integration.test_desktop_claude_adapter import ROOT, execute
from integration.test_desktop_claude_adapter import profile as profile
from integration.test_desktop_claude_asset_lifecycle import HELP, install_desktop, release_payload


@pytest.fixture
def desktop(profile):
    plugin = profile.materials / "plugin"
    for folder in ("agents", "agent-templates", "commands", "config", "skills"):
        shutil.copytree(ROOT / "plugin" / folder, plugin / folder)
    shutil.copyfile(ROOT / "plugin/loop.md", plugin / "loop.md")
    return profile


def test_desktop_only_preview_connect_repair_and_disconnect(desktop):
    # Given a new profile, preview gives a short count without writing any files.
    # When connected, all the announced commands and templates are present.
    # Repair puts a lost command back and disconnect removes the installed originals.
    preview, = adapters.change([desktop], "connect", dry_run=True)
    assert preview.changes == ["会添加 8 条命令、4 个技能、8 个 agent 模板和 loop.md。"]
    assert not list(desktop.root.iterdir()) and not adapter_state.read_state(desktop)
    assert execute(desktop, "status").changes == preview.changes

    applied, = adapters.change([desktop], "connect")
    assert applied.changed and applied.needs_reload
    plugin = desktop.materials / "plugin"
    files = [path.relative_to(plugin) for folder in ("commands", "skills", "agents")
             for path in (plugin / folder).rglob("*") if path.is_file()]
    for name in [*files, "loop.md"]:
        assert (desktop.root / name).read_bytes() == (plugin / name).read_bytes()
    assert not adapters.change([desktop], "connect", dry_run=True)[0].changed
    command = desktop.root / "commands/os-status.md"
    command.unlink()
    assert execute(desktop, "status").reason == "assets_incomplete"
    repair, = adapters.change([desktop], "repair", dry_run=True)
    assert repair.changed and repair.changes == ["会添加 1 条命令。"]
    assert not command.exists()
    assert adapters.change([desktop], "repair")[0].changed
    assert command.read_bytes() == (plugin / "commands/os-status.md").read_bytes()
    assert not adapters.change([desktop], "repair")[0].changed
    adapters.change([desktop], "disconnect")
    assert not any((desktop.root / name).exists() for name in [*files, "loop.md"])
    assert not (desktop.root / "skills/os-channel").exists()
    assert not adapter_state.read_state(desktop)


def test_preserve_existing_and_modified_files(desktop):
    # Given an existing original and a user command, only actual changes belong in the receipt.
    # A user edit after connection survives repair and disconnect as well.
    root = desktop.root
    (root / "commands").mkdir()
    original = root / "commands/os-status.md"
    shutil.copyfile(desktop.materials / "plugin/commands/os-status.md", original)
    own = root / "commands/os-help.md"
    own.write_bytes(b"my command")
    preview, = adapters.change([desktop], "connect", dry_run=True)
    assert preview.kept == ["commands/os-help.md"]
    # The unmodified existing command and the personal one both need no write.
    assert "6 条命令" in preview.changes[0]
    result, = adapters.change([desktop], "connect")
    assert result.kept == preview.kept
    receipt = adapter_state.read_state(desktop)["active"]["assets"]
    assert "commands/os-status.md" not in receipt and "commands/os-help.md" not in receipt
    assert "agents/reviewer.md" in receipt
    edited = root / "agents/reviewer.md"
    edited.write_bytes(b"edited")
    custom = root / "skills/os-channel/custom"
    custom.write_bytes(b"unrelated")
    assert "agents/reviewer.md" in adapters.change([desktop], "repair")[0].kept
    assert "agents/reviewer.md" in adapters.change([desktop], "disconnect")[0].kept
    assert original.read_bytes() == (desktop.materials / "plugin/commands/os-status.md").read_bytes()
    assert (own.read_bytes(), edited.read_bytes(), custom.read_bytes()) == (b"my command", b"edited", b"unrelated")


def test_prepare_does_not_authorize_overwriting_a_later_edit(desktop):
    # Given a pending connection, a file created by the user before publication must survive.
    assert execute(desktop, "connect", "prepare", "late").ok
    prompt = desktop.root / "loop.md"
    assert not prompt.exists()
    prompt.write_bytes(b"late edit")
    result = execute(desktop, "connect", "commit", "late")
    assert result.ok and "loop.md" in result.kept
    assert execute(desktop, "connect", "finish", "late").ok
    assert "loop.md" not in adapter_state.read_state(desktop)["active"]["assets"]
    adapters.change([desktop], "disconnect")
    assert prompt.read_bytes() == b"late edit"


@pytest.mark.parametrize("finish", ["commit", "undo"])
def test_a_file_installed_elsewhere_after_prepare_is_not_claimed(desktop, finish):
    # Another installer can supply the identical prompt while this integration is only prepared.
    assert execute(desktop, "connect", "prepare", "other").ok
    prompt = desktop.root / "loop.md"
    shipped = desktop.materials / "plugin/loop.md"
    shutil.copyfile(shipped, prompt)
    assert execute(desktop, "connect", finish, "other").ok
    assert execute(desktop, "connect", "finish", "other").ok
    if finish == "commit":
        assert "loop.md" not in adapter_state.read_state(desktop)["active"]["assets"]
        adapters.change([desktop], "disconnect")
    assert prompt.read_bytes() == shipped.read_bytes()


def test_linked_skills_and_their_contents_stay_outside_the_receipt(desktop, tmp_path):
    # Given a shared skills directory, applying or removing the connection never follows it.
    external = tmp_path / "shared"
    external.mkdir()
    try:
        (desktop.root / "skills").symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Cannot create directory links: {exc}")
    connected, = adapters.change([desktop], "connect")
    assert "skills" in connected.kept
    assert not any(name.startswith("skills/") for name in adapter_state.read_state(desktop)["active"]["assets"])
    adapters.change([desktop], "disconnect")
    assert not list(external.iterdir()) and (desktop.root / "skills").is_symlink()


def test_repair_upgrades_a_hooks_only_receipt_without_claiming_old_commands(desktop):
    # A previous desktop version wrote only the registration. One existing file already matches the release.
    plugin = desktop.materials / "plugin"
    held = desktop.materials / "not-shipped"
    held.mkdir()
    for name in ("agents", "commands", "skills", "loop.md", "config"):
        (plugin / name).rename(held / name)
    adapters.change([desktop], "connect")
    assert "assets" not in adapter_state.read_state(desktop)["active"]
    for entry in held.iterdir():
        entry.rename(plugin / entry.name)
    (desktop.root / "commands").mkdir()
    shutil.copyfile(plugin / HELP, desktop.root / HELP)

    # When repair runs it fills gaps, then disconnect keeps the original file.
    assert execute(desktop, "status").reason == "assets_incomplete"
    adapters.change([desktop], "repair")
    assert (desktop.root / "agents/builder.md").exists()
    adapters.change([desktop], "disconnect")
    assert (desktop.root / HELP).read_bytes() == (plugin / HELP).read_bytes()
    assert not (desktop.root / "agents/builder.md").exists()


def test_uninstall_withdraws_only_desktop_files_even_after_a_user_edit(profile, tmp_path, monkeypatch):
    medium = release_payload(tmp_path / "seed", "uninstall", {HELP: b"shipped", "loop.md": b"prompt"})
    target = install_desktop(profile, medium, monkeypatch)
    stopped = RuntimeStatus(ok=True, state="stopped", url=target.api_url, port=1, db_path=str(tmp_path / "db"))
    monkeypatch.setattr(runtime, "inspect", lambda **_: stopped)
    monkeypatch.setattr(runtime, "apply", lambda *_a, **_kw: pytest.fail("offline service was started"))
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    adapters.change([target], "connect")
    assert (target.root / HELP).read_bytes() == b"shipped"
    (target.root / "loop.md").write_bytes(b"user prompt")
    preview = maintenance.run("uninstall", dry_run=True)
    assert preview["ok"] and preview["profiles"][0]["kept"] == ["loop.md"]
    assert preview["profiles"][0]["changes"] == ["会移除 1 条命令。"]
    assert (target.root / HELP).exists()
    result = maintenance.run("uninstall")
    assert result["ok"] and result["profiles"][0]["kept"] == ["loop.md"]
    assert not (target.root / HELP).exists()
    assert (target.root / "loop.md").read_bytes() == b"user prompt"


def test_terminal_preview_separates_the_single_summary_from_preserved_names(profile, tmp_path, monkeypatch):
    medium = release_payload(tmp_path / "seed", "preview", {
        HELP: b"help", "commands/os-status.md": b"status", "loop.md": b"prompt",
    })
    target = install_desktop(profile, medium, monkeypatch)
    (target.root / "loop.md").write_bytes(b"private text")
    preview = CliRunner().invoke(app, ["adapter", "connect", "--host", "cc", "--root", str(target.root), "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert preview.output.count("会添加 2 条命令。") == 1
    assert "保留 loop.md" in preview.output and "private text" not in preview.output
    assert "重新载入" not in preview.output
    assert "os-status.md" not in preview.output and not (target.root / HELP).exists()
