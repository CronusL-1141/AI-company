"""Codex role files through the real adapter CLI, by the install receipt (design §9.2, task 4559ba83).

Each case runs ``scripts/codex_adapter.py`` (install, plain update, uninstall) with
HOME and CODEX_HOME pointed at throwaway folders and reads ``<codex-home>/agents``
and the receipt back from disk.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "plugin" / "harness" / "codex" / "agents"


@pytest.fixture()
def adapter(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    codex_home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:49152")
    spec = importlib.util.spec_from_file_location("codex_adapter_agents", ROOT / "scripts" / "codex_adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(*args: str) -> int:
        return module.main([*args, "--codex-home", str(codex_home), "--python", sys.executable])

    return module, codex_home, run


def _roles(codex_home: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((codex_home / "agents").glob("*.toml"))}


def _shipped() -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(SHIPPED.glob("*.toml"))}


def _receipt(module, codex_home: Path) -> dict:
    return json.loads((codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME).read_text("utf-8"))


def test_install_writes_the_four_roles_and_records_them(adapter) -> None:
    module, codex_home, run = adapter
    assert run("install") == 0
    assert _roles(codex_home) == _shipped()
    assert set(_shipped()) == {"architect.toml", "builder.toml", "researcher.toml", "reviewer.toml"}
    receipt = _receipt(module, codex_home)
    assert receipt["agents"] == {name: hashlib.sha256(data).hexdigest() for name, data in _shipped().items()}
    assert receipt["retired_agents"] == {}


def test_update_refreshes_its_own_old_bytes_and_keeps_the_users_edit(adapter, capsys) -> None:
    module, codex_home, run = adapter
    assert run("install") == 0
    builder, reviewer = codex_home / "agents" / "builder.toml", codex_home / "agents" / "reviewer.toml"
    # builder: the adapter's own older bytes (the receipt says so); reviewer: edited by the user.
    old = b'name = "builder"\ndescription = "old"\ndeveloper_instructions = """\nold\n"""\n'
    builder.write_bytes(old)
    receipt_path = codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME
    receipt = json.loads(receipt_path.read_text("utf-8"))
    receipt["agents"]["builder.toml"] = hashlib.sha256(old).hexdigest()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    edited = reviewer.read_bytes() + b"# my own note\n"
    reviewer.write_bytes(edited)

    assert run("update", "--no-migrate-data") == 0
    assert builder.read_bytes() == _shipped()["builder.toml"]
    assert reviewer.read_bytes() == edited
    assert f"保留用户修改或来源未知的 Codex 角色文件，未覆盖: {reviewer}" in capsys.readouterr().out
    assert "reviewer.toml" not in _receipt(module, codex_home)["agents"]


def test_an_unknown_same_name_role_is_never_overwritten(adapter, capsys) -> None:
    module, codex_home, run = adapter
    agents = codex_home / "agents"
    agents.mkdir()
    mine = agents / "reviewer.toml"
    mine.write_text('name = "reviewer"\ndescription = "mine"\ndeveloper_instructions = "review my way"\n',
                    encoding="utf-8")
    before = mine.read_bytes()
    assert run("install") == 0
    assert mine.read_bytes() == before
    assert "reviewer.toml" not in _receipt(module, codex_home)["agents"]
    roles = _roles(codex_home)
    assert {n: d for n, d in roles.items() if n != "reviewer.toml"} == {
        n: d for n, d in _shipped().items() if n != "reviewer.toml"}


def test_uninstall_removes_only_the_recorded_bytes(adapter, capsys) -> None:
    module, codex_home, run = adapter
    agents = codex_home / "agents"
    agents.mkdir()
    old_role = agents / "engineering-code-reviewer.toml"  # an old role nobody's receipt knows
    old_role.write_text('name = "code-reviewer"\n', encoding="utf-8")
    assert run("install") == 0
    edited = agents / "architect.toml"
    edited.write_bytes(edited.read_bytes() + b"# mine\n")
    assert run("uninstall", "--apply") == 0
    assert {p.name for p in agents.glob("*.toml")} == {"engineering-code-reviewer.toml", "architect.toml"}
    assert f"保留用户修改或来源未知的 Codex 角色文件: {edited}" in capsys.readouterr().out


def test_an_unreadable_role_is_named_and_the_uninstall_preview_completes(adapter, capsys) -> None:
    """Final review: one recorded role that cannot be read is kept and named; the preview and the
    uninstall of everything else go on."""
    module, codex_home, run = adapter
    assert run("install") == 0
    reviewer = codex_home / "agents" / "reviewer.toml"
    reviewer.chmod(0)
    try:
        capsys.readouterr()
        assert run("uninstall") == 0  # the preview (uninstall writes only with --apply)
        preview = capsys.readouterr().out
        assert run("uninstall", "--apply") == 0
        assert reviewer.exists()
    finally:
        reviewer.chmod(0o644)
    assert f"无法判定的 Codex 角色文件（读不出），保留未删: {reviewer}" in preview
    assert str(codex_home / "agents" / "builder.toml") in preview
    assert _roles(codex_home) == {"reviewer.toml": _shipped()["reviewer.toml"]}


def test_an_unreadable_hook_is_named_and_the_uninstall_preview_completes(adapter, capsys) -> None:
    """Final review follow-up: a hook file that cannot be read is judged by the same rule as a role: kept and
    named, while the preview and the uninstall of everything else (registration and receipt included) go on."""
    module, codex_home, run = adapter
    assert run("install") == 0
    observer = codex_home / "hooks" / module.OBSERVER_DIRNAME
    hook = observer / "session_bootstrap_codex.py"  # an entry stub at the root, judged by the receipt
    running = observer / "versions" / (observer / "CURRENT").read_text().strip()
    hook.chmod(0)
    try:
        capsys.readouterr()
        assert run("uninstall") == 0
        preview = capsys.readouterr().out
        assert run("uninstall", "--apply") == 0
        assert hook.exists()
    finally:
        hook.chmod(0o644)
    assert f"无法判定的 hook 文件（读不出），保留未删: {hook}" in preview
    assert str(observer / "send_event_codex.py") in preview and str(running / "user_notice.py") in preview
    assert sorted(p.name for p in observer.iterdir()) == [hook.name], "the rest, receipt and versions included, is gone"
    assert str(observer) not in (codex_home / "hooks.json").read_text("utf-8"), "no OS registration is left"
    assert _roles(codex_home) == {}


def test_a_role_the_adapter_stops_shipping_is_tracked_then_removed_on_uninstall(adapter, tmp_path) -> None:
    module, codex_home, run = adapter
    assert run("install") == 0
    receipt_path = codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME
    receipt = json.loads(receipt_path.read_text("utf-8"))
    retired = codex_home / "agents" / "old-role.toml"
    retired.write_text('name = "old-role"\n', encoding="utf-8")
    receipt["agents"]["old-role.toml"] = hashlib.sha256(retired.read_bytes()).hexdigest()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    assert run("update", "--no-migrate-data") == 0
    assert retired.exists(), "update keeps a retired role as an audit record"
    assert "old-role.toml" in _receipt(module, codex_home)["retired_agents"]
    assert run("uninstall", "--apply") == 0
    assert not (codex_home / "agents").exists(), "every role was the adapter's: the folder goes too"


def test_a_role_replaced_by_a_link_is_the_users_and_the_update_still_runs(adapter, tmp_path, capsys) -> None:
    """A link to the receipt's own bytes is still the user's arrangement: kept, never written through."""
    module, codex_home, run = adapter
    assert run("install") == 0
    builder = codex_home / "agents" / "builder.toml"
    old = b'name = "builder"\ndescription = "old"\ndeveloper_instructions = """\nold\n"""\n'
    receipt_path = codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME
    receipt = json.loads(receipt_path.read_text("utf-8"))
    receipt["agents"]["builder.toml"] = hashlib.sha256(old).hexdigest()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    kept = tmp_path / "dotfiles" / "builder.toml"
    kept.parent.mkdir()
    kept.write_bytes(old)
    builder.unlink()
    builder.symlink_to(kept)

    assert run("update", "--no-migrate-data") == 0
    assert builder.is_symlink() and builder.resolve() == kept.resolve() and kept.read_bytes() == old
    named = f"保留在链接处或其下的 Codex 角色文件（用户自己的安排，{builder} -> {kept}），未写入: {builder}"
    assert named in capsys.readouterr().out
    assert "builder.toml" not in _receipt(module, codex_home)["agents"]
    assert run("uninstall", "--apply") == 0
    assert builder.is_symlink() and kept.read_bytes() == old


def test_identical_bytes_the_receipt_never_recorded_stay_the_users(adapter, capsys) -> None:
    """Only bytes the receipt records are the adapter's: a same-byte copy the user placed is not claimed."""
    module, codex_home, run = adapter
    agents = codex_home / "agents"
    agents.mkdir()
    mine = agents / "reviewer.toml"
    mine.write_bytes(_shipped()["reviewer.toml"])
    assert run("install") == 0
    assert "reviewer.toml" not in _receipt(module, codex_home)["agents"]
    assert f"保留用户修改或来源未知的 Codex 角色文件，未覆盖: {mine}" in capsys.readouterr().out
    assert run("uninstall", "--apply") == 0
    assert mine.read_bytes() == _shipped()["reviewer.toml"]


def test_a_linked_agents_folder_is_skipped_and_named_never_aborting(adapter, tmp_path, capsys) -> None:
    module, codex_home, run = adapter
    shared = tmp_path / "dotfiles" / "codex-agents"
    shared.mkdir(parents=True)
    (shared / "mine.toml").write_text('name = "mine"\n', encoding="utf-8")
    (codex_home / "agents").symlink_to(shared, target_is_directory=True)
    assert run("install") == 0
    out = capsys.readouterr().out
    assert sorted(p.name for p in shared.iterdir()) == ["mine.toml"], "nothing written through the link"
    assert f"（用户自己的安排，{codex_home / 'agents'} -> {shared}）" in out, "the link and where it points"
    assert _receipt(module, codex_home)["agents"] == {}
    assert (codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME).is_file(), "the rest installed"
    assert run("update", "--no-migrate-data") == 0
    assert run("uninstall", "--apply") == 0
    assert sorted(p.name for p in shared.iterdir()) == ["mine.toml"]
    assert (codex_home / "agents").is_symlink()


def test_status_treats_roles_in_a_linked_agents_folder_like_update_does(adapter, tmp_path, capsys) -> None:
    """Review round 8: update skips them, so status must not call them missing (an upgrade checks status)."""
    module, codex_home, run = adapter
    shared = tmp_path / "dotfiles" / "codex-agents"
    shared.mkdir(parents=True)
    (codex_home / "agents").symlink_to(shared, target_is_directory=True)
    assert run("install") == 0
    capsys.readouterr()
    assert module.status(ROOT, codex_home, Path(sys.executable)) == 0
    roles = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("角色"))
    assert "缺失 0" in roles and "链接 4" in roles


def test_a_failed_uninstall_puts_files_back_with_their_modes(adapter, monkeypatch) -> None:
    """Review round 8: the rollback of an uninstall restores bytes and permissions alike."""
    import stat

    module, codex_home, run = adapter
    assert run("install") == 0
    observer = codex_home / "hooks" / module.OBSERVER_DIRNAME
    for path in observer.glob("*.py"):
        path.chmod(0o750)
    for path in (codex_home / "agents").glob("*.toml"):
        path.chmod(0o640)
    (codex_home / "hooks.json").chmod(0o640)
    watched = [*observer.glob("*.py"), *(codex_home / "agents").glob("*.toml"), codex_home / "hooks.json"]
    before = {path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in watched}
    real_unlink = module._managed.unlink

    def unlink(root, path, **options):
        if path.name == module.META_NAME:  # the last file of the uninstall
            raise OSError("injected unlink failure")
        real_unlink(root, path, **options)

    monkeypatch.setattr(module._managed, "unlink", unlink)
    with pytest.raises(OSError, match="injected"):
        module.uninstall(ROOT, codex_home, Path(sys.executable), dry_run=False)
    assert {path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in watched} == before


def test_uninstall_drops_the_os_registration_and_keeps_a_linked_hook(adapter, tmp_path, capsys) -> None:
    """Review round 9 (Leader ruling): uninstalling removes what is the OS's (registration, receipt);
    a hook the user replaced with a link stays, and is named."""
    module, codex_home, run = adapter
    assert run("install") == 0
    observer = codex_home / "hooks" / module.OBSERVER_DIRNAME
    hook = observer / "session_bootstrap_codex.py"  # an entry stub at the root
    mine = tmp_path / "dotfiles" / "session_bootstrap_codex.py"
    mine.parent.mkdir()
    mine.write_bytes(hook.read_bytes())
    hook.unlink()
    hook.symlink_to(mine)
    capsys.readouterr()
    assert module.uninstall(ROOT, codex_home, Path(sys.executable), dry_run=False) == 0
    out = capsys.readouterr().out
    assert hook.is_symlink() and mine.is_file()
    assert f"保留在链接处或其下的文件（用户自己的安排，{hook} -> {mine}）: {hook}" in out
    assert not (observer / module.META_NAME).exists(), "the receipt is gone"
    document = json.loads((codex_home / "hooks.json").read_text("utf-8"))
    assert str(observer) not in json.dumps(document), "no OS registration is left"
