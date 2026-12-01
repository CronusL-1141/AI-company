"""Agent templates through the real installer, updater and uninstaller, by byte ownership.

Design docs/agent-templates-v2-design.md §10.1-§10.2 (task 0daeae48). Each case
runs install.py / scripts/update.py / scripts/uninstall.py functions with HOME and
CLAUDE_CONFIG_DIR pointed at throwaway folders, then reads the config folder's
agents/ back from disk. "Released v1.17.1" is the fixture copy of the 25 templates
that release shipped (tests/fixtures/agent-templates-v1.17.1); the template ledger
knows their bytes.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "plugin" / "agents"
RELEASE = ROOT / "tests" / "fixtures" / "agent-templates-v1.17.1"
KEPT = {"debate-advocate.md", "debate-critic.md", "support-meeting-facilitator.md", "team-member.md"}
NEW = {"architect.md", "builder.md", "researcher.md", "reviewer.md"}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def machine(tmp_path, monkeypatch):
    """A throwaway HOME and config folder, and the three real entry points loaded from this checkout."""
    home, config = tmp_path / "home", tmp_path / "config"
    home.mkdir()
    config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    installer = _load(ROOT / "install.py", "_lifecycle_install")
    # Hooks and MCP registration have their own tests; here they would call the real CLI.
    # (register_hooks is what v1.17.1's updater calls; switch_hook_chains is today's.)
    monkeypatch.setattr(installer, "register_global_mcp", lambda *_a, **_k: None)
    monkeypatch.setattr(installer, "register_hooks", lambda *_a, **_k: None)
    monkeypatch.setattr(installer, "switch_hook_chains",  # every chain switched, nothing left to finish
                        lambda _root, folders: {folder: SimpleNamespace(finish=lambda: None) for folder in folders})
    updater = _load(ROOT / "scripts" / "update.py", "_lifecycle_update")
    uninstaller = _load(ROOT / "scripts" / "uninstall.py", "_lifecycle_uninstall")
    return config / "agents", installer, updater, uninstaller


def _update(updater, installer) -> None:
    """The updater's install-surface step for this session's config folder (as with --config-dir)."""
    updater._refresh_install_surface(ROOT, installer, [installer._hook_core().cc_config_dir()])


def _seed_release(agents: Path) -> None:
    agents.mkdir(parents=True, exist_ok=True)
    for template in RELEASE.glob("*.md"):
        (agents / template.name).write_bytes(template.read_bytes())


def _on_disk(agents: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(agents.glob("*.md"))}


def _shipped() -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(SHIPPED.glob("*.md"))}


def test_fresh_install_lands_exactly_the_shipped_set(machine) -> None:
    agents, installer, _updater, _uninstaller = machine
    installer.copy_agent_templates(ROOT)
    assert _on_disk(agents) == _shipped()
    assert set(_on_disk(agents)) == KEPT | NEW


def test_update_from_the_release_retires_refreshes_and_adds(machine, capsys) -> None:
    agents, installer, updater, _uninstaller = machine
    _seed_release(agents)
    assert len(_on_disk(agents)) == 25
    _update(updater, installer)
    assert _on_disk(agents) == _shipped(), "21 retired removed, 4 kept refreshed, 4 new installed"
    assert "21 retired removed" in capsys.readouterr().out


def test_update_keeps_templates_the_user_edited(machine, capsys) -> None:
    agents, installer, updater, _uninstaller = machine
    _seed_release(agents)
    edited_retired = agents / "engineering-sre.md"
    edited_kept = agents / "team-member.md"
    for path in (edited_retired, edited_kept):
        path.write_bytes(path.read_bytes() + b"\n- My own rule.\n")
    before = {path.name: path.read_bytes() for path in (edited_retired, edited_kept)}
    _update(updater, installer)
    out = capsys.readouterr().out
    on_disk = _on_disk(agents)
    assert {name: on_disk[name] for name in before} == before
    assert f"[KEEP] {edited_retired}" in out and f"[KEEP] {edited_kept}" in out
    expected = {**_shipped(), **before}
    assert on_disk == expected, "every other release template retired or refreshed"


@pytest.mark.parametrize("entry", ["install", "update"])
def test_the_users_own_same_name_template_is_never_overwritten(machine, capsys, entry) -> None:
    agents, installer, updater, _uninstaller = machine
    agents.mkdir()
    mine = agents / "reviewer.md"
    mine.write_text("---\nname: reviewer\ndescription: my reviewer\n---\nReview my way.\n", encoding="utf-8")
    before = mine.read_bytes()
    if entry == "install":
        installer.copy_agent_templates(ROOT)
    else:
        _update(updater, installer)
    assert mine.read_bytes() == before
    assert f"[KEEP] {mine}" in capsys.readouterr().out
    on_disk = _on_disk(agents)
    assert {name: data for name, data in on_disk.items() if name != "reviewer.md"} == {
        name: data for name, data in _shipped().items() if name != "reviewer.md"}


def test_uninstall_removes_only_the_os_bytes(machine, capsys) -> None:
    agents, installer, _updater, uninstaller = machine
    _seed_release(agents)  # a machine that never updated: 21 retired leftovers in OS bytes
    installer_free = agents / "my-writer.md"
    installer_free.write_text("---\nname: my-writer\n---\nWrite clearly.\n", encoding="utf-8")
    edited = agents / "engineering-sre.md"
    edited.write_bytes(edited.read_bytes() + b"\n- mine\n")
    mine = agents / "builder.md"
    mine.write_text("---\nname: builder\n---\nMy builder.\n", encoding="utf-8")
    kept = {path.name: path.read_bytes() for path in (installer_free, edited, mine)}

    uninstaller.remove_agent_templates(dry_run=True)
    assert len(_on_disk(agents)) == 27, "a dry run removes nothing"
    uninstaller.remove_agent_templates(dry_run=False)

    assert _on_disk(agents) == kept
    out = capsys.readouterr().out
    assert f"[KEEP]   {edited}" in out and f"[KEEP]   {mine}" in out
    assert "[REMOVE] 24 agent template(s)" in out


def test_second_config_folder_is_its_own_install_surface(machine, tmp_path, capsys) -> None:
    agents, installer, _updater, _uninstaller = machine
    _seed_release(agents)
    second = tmp_path / "second-config"
    second.mkdir()
    installer.apply_config_dir(str(second))
    installer.copy_agent_templates(ROOT)
    assert _on_disk(second / "agents") == _shipped()
    assert len(_on_disk(agents)) == 25, "the first folder is not touched"


def test_without_a_ledger_only_missing_templates_are_installed(machine, tmp_path, capsys) -> None:
    agents, installer, _updater, _uninstaller = machine
    _seed_release(agents)
    tree = tmp_path / "tree"
    (tree / "plugin").mkdir(parents=True)
    (tree / "plugin" / "agents").symlink_to(SHIPPED, target_is_directory=True)
    installer.copy_agent_templates(tree)  # no plugin/config/agent-template-ledger.json in this tree
    on_disk = _on_disk(agents)
    assert "[WARN]" in capsys.readouterr().out
    release = {path.name: path.read_bytes() for path in RELEASE.glob("*.md")}
    assert {name: on_disk[name] for name in release} == release, "nothing replaced or removed"
    assert {name: on_disk[name] for name in NEW} == {name: _shipped()[name] for name in NEW}


def test_health_status_counts_each_state_and_clears_after_update(machine) -> None:
    """os_health_check's agent_templates section, before and after an update, read from disk."""
    from aiteam.services.agent_template_registry import installed_template_status

    agents, installer, updater, _uninstaller = machine
    _seed_release(agents)
    (agents / "engineering-sre.md").write_bytes((agents / "engineering-sre.md").read_bytes() + b"\nmine\n")
    (agents / "reviewer.md").write_text("---\nname: reviewer\n---\nmine\n", encoding="utf-8")
    before = installed_template_status()
    assert before["status"] == "attention" and before["install"] == "source"
    # v1.17.1's debate pair and facilitator are unchanged since; team-member was rewritten.
    assert before["counts"] == {"current": 3, "stale": 1, "modified": 1, "missing": 3,
                                "retired": 20, "retired_modified": 1, "linked": 0, "unknown": 0}
    assert before["modified"]["files"] == ["reviewer.md"]
    assert "install.py --update" in before["stale"]["hint"]

    _update(updater, installer)
    after = installed_template_status()
    assert after["status"] == "ok"
    assert after["counts"] == {"current": 7, "stale": 0, "modified": 1, "missing": 0,
                               "retired": 0, "retired_modified": 1, "linked": 0, "unknown": 0}


def test_health_status_lists_project_versions_behind_the_installed_sources(machine, tmp_path, monkeypatch) -> None:
    """§7.5: a project's composed agent built from an older template source is reported with the fix."""
    from aiteam.services.agent_template_registry import installed_template_status

    agents, installer, _updater, _uninstaller = machine
    installer.copy_agent_templates(ROOT)
    project = tmp_path / "project"
    shutil.copytree(ROOT / ".claude" / "agent-slots", project / ".claude" / "agent-slots")
    shutil.copytree(ROOT / ".claude" / "agents", project / ".claude" / "agents")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    assert "project_composed" not in installed_template_status()
    composed = project / ".claude" / "agents" / "builder.md"
    lines = composed.read_text(encoding="utf-8").splitlines(keepends=True)
    lines[2] = f"# aiteam-compose template={'0' * 64} slots={'1' * 64}\n"  # built from another source
    composed.write_text("".join(lines), encoding="utf-8")
    status = installed_template_status()
    assert status["status"] == "attention"
    assert status["project_composed"]["files"] == ["builder.md"]
    assert "aiteam agents compose" in status["project_composed"]["hint"]


# ---------------------------------------------------------------------------
# Batch 3 review: cross-release update, links and folders, damaged ledgers
# ---------------------------------------------------------------------------

def test_the_v1_17_1_updater_drives_the_new_installer(machine) -> None:
    """v1.17.1's update.py, already in memory, calls the new copy_agent_templates(root, overwrite=True)."""
    agents, installer, _updater, _uninstaller = machine
    old_updater = _load(ROOT / "tests" / "fixtures" / "release-v1.17.1" / "update.py", "_v1171_update")
    _seed_release(agents)
    old_updater._refresh_install_surface(ROOT, installer)
    assert _on_disk(agents) == _shipped()


@pytest.mark.parametrize("kind", ["live-link", "dangling-link", "folder"])
def test_links_and_folders_are_the_users_and_never_followed(machine, tmp_path, capsys, kind) -> None:
    agents, installer, updater, uninstaller = machine
    agents.mkdir()
    target = agents / "reviewer.md"
    elsewhere = tmp_path / "my-dotfiles" / "reviewer.md"
    elsewhere.parent.mkdir()
    if kind == "live-link":  # even a link to the shipped bytes is the user's arrangement
        elsewhere.write_bytes((SHIPPED / "reviewer.md").read_bytes())
        target.symlink_to(elsewhere)
    elif kind == "dangling-link":
        target.symlink_to(elsewhere)
    else:
        target.mkdir()
    before = elsewhere.read_bytes() if elsewhere.exists() else None
    _update(updater, installer)
    uninstaller.remove_agent_templates(dry_run=False)
    out = capsys.readouterr().out
    assert target.is_symlink() if kind != "folder" else target.is_dir()
    assert (elsewhere.read_bytes() if elsewhere.exists() else None) == before, "the link was not followed"
    # A link is named with where it points (one line per link); a folder is kept like the user's file.
    assert (f"[SKIP] {target} is your own link" if kind != "folder" else f"[KEEP] {target}") in out


def test_uninstall_keeps_bytes_the_ledger_does_not_list(machine, tmp_path, capsys) -> None:
    """A ledger that misses the current hash does not license deleting the current file."""
    agents, installer, _updater, uninstaller = machine
    installer.copy_agent_templates(ROOT)
    tree = tmp_path / "tree"
    (tree / "plugin" / "config").mkdir(parents=True)
    (tree / "plugin" / "agents").symlink_to(SHIPPED, target_is_directory=True)
    ledger = json.loads((ROOT / "plugin" / "config" / "agent-template-ledger.json").read_text("utf-8"))
    current = hashlib.sha256((SHIPPED / "builder.md").read_bytes()).hexdigest()
    ledger["active"]["builder.md"] = [h for h in ledger["active"]["builder.md"] if h != current] or ["0" * 64]
    (tree / "plugin" / "config" / "agent-template-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
    uninstaller._installer()  # load this checkout's installer before pointing the uninstaller at the tree
    uninstaller.ROOT = tree
    uninstaller.remove_agent_templates(dry_run=False)
    assert (agents / "builder.md").read_bytes() == (SHIPPED / "builder.md").read_bytes()
    assert not (agents / "reviewer.md").exists()


def test_a_damaged_ledger_changes_nothing(machine, tmp_path, capsys) -> None:
    agents, installer, _updater, uninstaller = machine
    _seed_release(agents)
    tree = tmp_path / "tree"
    (tree / "plugin" / "config").mkdir(parents=True)
    (tree / "plugin" / "agents").symlink_to(SHIPPED, target_is_directory=True)
    ledger = json.loads((ROOT / "plugin" / "config" / "agent-template-ledger.json").read_text("utf-8"))
    ledger["retired"]["engineering-sre.md"].append({"not": "a hash"})
    (tree / "plugin" / "config" / "agent-template-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
    installer.copy_agent_templates(tree)
    uninstaller._installer()  # load this checkout's installer before pointing the uninstaller at the tree
    uninstaller.ROOT = tree
    uninstaller.remove_agent_templates(dry_run=False)
    out = capsys.readouterr().out
    release = {p.name: p.read_bytes() for p in RELEASE.glob("*.md")}
    assert {name: data for name, data in _on_disk(agents).items() if name in release} == release
    assert "[WARN]" in out and "[SKIP]" in out


# ---------------------------------------------------------------------------
# Review round 6: the one link rule (services.managed_paths) for the template installer
# ---------------------------------------------------------------------------

def test_a_linked_agents_folder_is_the_users_for_install_update_and_uninstall(machine, tmp_path, capsys) -> None:
    """agents/ moved to a dotfiles folder and linked back: nothing in it is written, refreshed or removed."""
    agents, installer, updater, uninstaller = machine
    _seed_release(agents)
    shared = tmp_path / "dotfiles" / "agents"
    shared.parent.mkdir()
    agents.rename(shared)
    agents.symlink_to(shared, target_is_directory=True)
    before = _on_disk(shared)

    installer.copy_agent_templates(ROOT)
    _update(updater, installer)
    uninstaller.remove_agent_templates(dry_run=False)
    assert _on_disk(shared) == before and agents.is_symlink()
    out = capsys.readouterr().out
    # One line per step names the link and where it points; no template line under it.
    assert out.count(f"{agents} is your own link ({agents} -> {shared})") == 3 and "[KEEP]" not in out


def test_a_config_folder_that_is_a_link_installs_updates_and_uninstalls_normally(machine, tmp_path) -> None:
    """Maintainer ruling 2026-11-29: the managed root itself may be a link; only levels below it are checked."""
    agents, installer, updater, uninstaller = machine
    config = agents.parent
    real = tmp_path / "dotfiles" / "claude-config"
    real.parent.mkdir()
    config.rename(real)
    config.symlink_to(real, target_is_directory=True)
    _seed_release(agents)
    _update(updater, installer)
    assert _on_disk(real / "agents") == _shipped()
    uninstaller.remove_agent_templates(dry_run=False)
    assert _on_disk(real / "agents") == {}


def test_a_release_installed_with_crlf_line_endings_is_still_recognised(machine, capsys) -> None:
    """Review round 10: a Windows checkout copied the old templates with CRLF; they are the OS's all the same."""
    agents, installer, updater, uninstaller = machine
    agents.mkdir(parents=True, exist_ok=True)
    for template in RELEASE.glob("*.md"):
        (agents / template.name).write_bytes(template.read_bytes().replace(b"\n", b"\r\n"))
    _update(updater, installer)
    on_disk = _on_disk(agents)
    assert set(on_disk) == KEPT | NEW, "the 21 retired templates in CRLF were removed"
    assert {name: on_disk[name] for name in NEW} == {name: _shipped()[name] for name in NEW}
    assert "[KEEP]" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Final review: the user's agents/ link through a fresh source install and its retry
# ---------------------------------------------------------------------------

def _verify_line(installer, capsys, needle: str) -> str:
    """The line ``verify_installation`` prints for ``needle``; the rest of its checks are not this test's."""
    installer.verify_installation(ROOT)
    [line] = [row for row in capsys.readouterr().out.splitlines() if needle in row]
    return line.strip()


def test_an_empty_linked_agents_folder_is_skipped_and_named_never_failing_the_install(
        machine, tmp_path, capsys, monkeypatch) -> None:
    """agents/ is the user's link to an empty folder: no template goes there, one line says why and what to
    do, and neither the install nor its retry reports a failure. /os-doctor and E11 reach the same verdict."""
    from aiteam.services.agent_template_registry import installed_template_status
    from aiteam.services.notices.detectors import installed_copies

    agents, installer, _updater, _uninstaller = machine
    monkeypatch.setattr(installer, "package_problem", lambda _root: None)  # a probe of its own, not this test's
    shared = tmp_path / "dotfiles" / "agents"
    shared.mkdir(parents=True)
    agents.symlink_to(shared, target_is_directory=True)
    for _attempt in ("install", "retry"):
        installer.copy_agent_templates(ROOT)
        out = capsys.readouterr().out
        skip = [line for line in out.splitlines() if line.startswith("[SKIP]")]
        assert len(skip) == 1 and str(agents) in skip[0] and str(shared) in skip[0], out
        assert "[KEEP]" not in out
        line = _verify_line(installer, capsys, f"{agents}")
        assert not line.startswith("[FAIL]") and str(shared) in line, line
        assert _on_disk(shared) == {} and agents.is_symlink()
    status = installed_template_status()
    assert status["status"] == "ok" and "modified" not in status, status
    assert status["linked"]["links"] == [str(agents)] and str(shared) in status["linked"]["hint"]
    diff = installed_copies.compare_sync(installed_copies.source_baseline(), agents.parent)
    assert not [row for row in diff.stale if row.relative.startswith("agents/")]
    assert {row.relative for row in diff.skipped if row.relative.startswith("agents/")} == {
        f"agents/{name}" for name in _shipped()}


def test_the_install_check_counts_the_ledgers_templates_and_names_a_source_tree_missing_one(
        machine, tmp_path) -> None:
    """A source tree whose plugin/agents lost a template fails the check with the lookup's own sentence.

    Counting what the tree has (7/7) passed it; the ledger's active group says what it should have.
    """
    agents, installer, _updater, _uninstaller = machine
    installer.copy_agent_templates(ROOT)
    tree = tmp_path / "tree"
    for part in ("agents", "agent-templates"):
        shutil.copytree(ROOT / "plugin" / part, tree / "plugin" / part)
    (tree / "plugin" / "config").mkdir()
    shutil.copy2(ROOT / "plugin" / "config" / "agent-template-ledger.json", tree / "plugin" / "config")
    assert installer._template_check(tree, agents.parent)[1] is True
    (tree / "plugin" / "agents" / "builder.md").unlink()
    label, ok, required = installer._template_check(tree, agents.parent)
    assert not ok and required and "builder.md" in label and "安装不完整" in label, label
