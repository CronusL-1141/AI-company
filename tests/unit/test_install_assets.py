"""AI Team OS — installer asset-distribution tests.

Covers the skills/commands/agents distribution added so the independent
(source) install path ships the same assets as the marketplace plugin.
Regression guard for the 2026-07-22 gap: uninstalling the plugin dropped the
/os-* skills and commands entirely because install.py never distributed them,
and agents came from the project-level .claude/agents instead of the shipped
plugin/agents.

HOME points at tmp_path (and CLAUDE_CONFIG_DIR is unset), so the installer and
uninstaller resolve the default config folder there, through the same path
section (hook_core) they use on a real machine.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from testlib import use_home

from aiteam.hooks import hook_versions
from aiteam.services import agent_template_ledger as ledgers

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLUGIN_SKILLS = REPO_ROOT / "plugin" / "skills"
PLUGIN_COMMANDS = REPO_ROOT / "plugin" / "commands"
PLUGIN_AGENTS = REPO_ROOT / "plugin" / "agents"
RELEASE_AGENTS = REPO_ROOT / "tests" / "fixtures" / "agent-templates-v1.17.1"
PLUGIN_LOOP_MD = REPO_ROOT / "plugin" / "loop.md"
ASSET_LEDGER = REPO_ROOT / ledgers.ASSET_LEDGER_RELATIVE
USERS_BYTES = b"the user's own words\n"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def install_mod():
    return _load(REPO_ROOT / "install.py", "install_under_test")


@pytest.fixture()
def uninstall_mod():
    return _load(REPO_ROOT / "scripts" / "uninstall.py", "uninstall_under_test")


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    use_home(monkeypatch, home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home


def _skill_names() -> list[str]:
    return sorted(p.name for p in PLUGIN_SKILLS.iterdir() if p.is_dir())


def _command_names() -> list[str]:
    return sorted(p.name for p in PLUGIN_COMMANDS.glob("*.md"))


def _agent_names() -> list[str]:
    return sorted(p.name for p in PLUGIN_AGENTS.glob("*.md"))


def _isolating_templates(folder: Path) -> list[str]:
    """Templates under ``folder`` whose frontmatter, parsed the production way, sets ``isolation``."""
    from aiteam.services.agent_template_registry import parse_template

    parsed = {path.name: parse_template(path) for path in sorted(folder.glob("*.md"))}
    assert all(parsed.values()), f"unparsable templates: {[n for n, m in parsed.items() if not m]}"
    return [name for name, meta in parsed.items() if "isolation" in meta]


def _committed_versions(source: str):
    """Every committed version of ``source`` (path in this repository), newest first, from its history."""
    log = subprocess.run(["git", "-C", str(REPO_ROOT), "log", "--format=%H", "--", source],
                         capture_output=True, text=True)
    for commit in log.stdout.split() if log.returncode == 0 else ():
        shown = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{commit}:{source}"], capture_output=True)
        if shown.returncode == 0:
            yield shown.stdout


def _ledger_version(relative: str) -> bytes:
    """Bytes the asset ledger records for ``relative`` (path under the config folder) that the tree no longer ships.

    Taken from this repository's history: the ledger keeps only digests. A clone
    without that history (shallow, or a source archive) skips the test.
    """
    source = f"plugin/{relative}"
    current = (REPO_ROOT / source).read_bytes() if (REPO_ROOT / source).is_file() else None
    recorded = ledgers.load(ASSET_LEDGER).versions(relative)
    for data in _committed_versions(source):
        if data != current and ledgers.content_sha256(data) in recorded:
            return data
    pytest.skip(f"no older ledger version of {source} in this clone's history")


def _seed(config: Path, files: dict[str, bytes]) -> dict[Path, bytes]:
    """Write ``files`` (path under the config folder: bytes); {path: bytes} as written."""
    seeded = {}
    for relative, data in files.items():
        path = config / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        seeded[path] = data
    return seeded


# ---------------------------------------------------------------------------
# copy_skills
# ---------------------------------------------------------------------------

class TestCopySkills:
    def test_copies_every_skill_dir(self, install_mod, fake_home):
        install_mod.copy_skills(REPO_ROOT)
        dst = fake_home / ".claude" / "skills"
        for name in _skill_names():
            assert (dst / name / "SKILL.md").exists(), f"{name}/SKILL.md missing"

    def test_copies_nested_resources(self, install_mod, fake_home):
        """Nested resources (meeting-facilitate/templates/*) must survive."""
        install_mod.copy_skills(REPO_ROOT)
        dst = fake_home / ".claude" / "skills"
        templates = dst / "meeting-facilitate" / "templates"
        assert templates.is_dir()
        assert any(templates.glob("*.md")), "meeting-facilitate templates not copied"

    def test_fresh_install_skips_existing(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "skills" / "os-workflow"
        dst.mkdir(parents=True)
        sentinel = dst / "SKILL.md"
        sentinel.write_text("USER CUSTOM", encoding="utf-8")

        install_mod.copy_skills(REPO_ROOT, overwrite=False)

        assert sentinel.read_text(encoding="utf-8") == "USER CUSTOM"

    def test_update_refreshes_ledger_versions_and_keeps_the_users(self, install_mod, fake_home, capsys):
        """Design D6: an older OS version (in the asset ledger) is refreshed, other bytes are kept and named.

        Replaces "update overwrites whatever is there": bytes the ledger never saw are the user's.
        """
        config = fake_home / ".claude"
        stale, edited = "skills/os-workflow/SKILL.md", "skills/meeting-facilitate/SKILL.md"
        _seed(config, {stale: _ledger_version(stale), edited: USERS_BYTES})

        install_mod.copy_skills(REPO_ROOT, overwrite=True)

        assert (config / stale).read_bytes() == (REPO_ROOT / "plugin" / stale).read_bytes()
        assert (config / edited).read_bytes() == USERS_BYTES
        assert f"[KEEP] {config / edited}:" in capsys.readouterr().out

    def test_update_retires_the_release_checklist_only_in_the_bytes_the_os_shipped(self, install_mod, fake_home,
                                                                                  capsys):
        """The release checklist left the plugin for this repository's .claude/skills (ruling of 2026-12-08, item 2).

        An update over a release that installed it removes the copy that still holds the bytes
        the OS shipped, with the skill folder it empties; an edited copy is the user's and stays,
        named. The shipped bytes come from git history, not from the ledger under test.
        """
        config = fake_home / ".claude"
        installed = config / "skills" / "os-release" / "SKILL.md"
        shipped = next(_committed_versions("plugin/skills/os-release/SKILL.md"), None)
        if shipped is None:
            pytest.skip("no committed version of the release checklist in this clone's history")
        _seed(config, {"skills/os-release/SKILL.md": shipped})

        install_mod.copy_skills(REPO_ROOT, overwrite=True)

        assert not installed.parent.exists(), "the checklist in the OS's bytes survived the update"

        _seed(config, {"skills/os-release/SKILL.md": USERS_BYTES})
        capsys.readouterr()
        install_mod.copy_skills(REPO_ROOT, overwrite=True)

        assert installed.read_bytes() == USERS_BYTES
        assert f"[KEEP] {installed}:" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# copy_commands
# ---------------------------------------------------------------------------

class TestCopyCommands:
    def test_copies_every_command(self, install_mod, fake_home):
        install_mod.copy_commands(REPO_ROOT)
        dst = fake_home / ".claude" / "commands"
        for name in _command_names():
            assert (dst / name).exists(), f"command {name} missing"

    def test_fresh_install_skips_existing(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "commands"
        dst.mkdir(parents=True)
        (dst / "os-status.md").write_text("USER CUSTOM", encoding="utf-8")

        install_mod.copy_commands(REPO_ROOT, overwrite=False)

        assert (dst / "os-status.md").read_text(encoding="utf-8") == "USER CUSTOM"

    def test_update_refreshes_ledger_versions_and_keeps_the_users(self, install_mod, fake_home, capsys):
        """Design D6, as for skills: the ledger's older version is refreshed, the user's edit is kept and named."""
        config = fake_home / ".claude"
        stale, edited = "commands/os-status.md", "commands/os-task.md"
        _seed(config, {stale: _ledger_version(stale), edited: USERS_BYTES})

        install_mod.copy_commands(REPO_ROOT, overwrite=True)

        assert (config / stale).read_bytes() == (PLUGIN_COMMANDS / "os-status.md").read_bytes()
        assert (config / edited).read_bytes() == USERS_BYTES
        assert f"[KEEP] {config / edited}:" in capsys.readouterr().out

    @pytest.mark.parametrize("name", ["os-init.md", "os-watcher.md"])
    @pytest.mark.parametrize("overwrite", [False, True], ids=["install", "update"])
    def test_a_retired_command_goes_only_in_the_bytes_the_os_shipped(
        self, install_mod, fake_home, capsys, overwrite, name,
    ):
        """A command deleted from plugin/commands/ goes while it holds a version the ledger's retired group lists.

        Replaces "every name on RETIRED_COMMAND_FILES is deleted": under a retired name,
        bytes the OS never shipped are the user's and stay, named; other files are untouched.
        os-watcher.md muted the turn-end guard and went with it (wake design §9.2).
        """
        config = fake_home / ".claude"
        relative = f"commands/{name}"
        retired, other = config / relative, config / "commands" / "user-custom.md"
        assert name in install_mod.RETIRED_COMMAND_FILES, "the asset backup's manifest reads the retired names here"
        assert not (PLUGIN_COMMANDS / name).exists(), "a retired command is still shipped"
        assert relative in ledgers.load(ASSET_LEDGER).retired
        _seed(config, {relative: _ledger_version(relative), "commands/user-custom.md": b"keep"})

        install_mod.copy_commands(REPO_ROOT, overwrite=overwrite)

        assert not retired.exists(), "the retired command in the OS's bytes survived"
        assert other.read_bytes() == b"keep", "an unrelated command was touched"

        retired.write_bytes(USERS_BYTES)
        capsys.readouterr()
        install_mod.copy_commands(REPO_ROOT, overwrite=overwrite)

        assert retired.read_bytes() == USERS_BYTES
        assert f"[KEEP] {retired}:" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# copy_agent_templates - must use plugin/agents (the shipped set)
# ---------------------------------------------------------------------------

class TestCopyAgentTemplates:
    def test_uses_plugin_agents_superset(self, install_mod, fake_home):
        install_mod.copy_agent_templates(REPO_ROOT)
        dst = fake_home / ".claude" / "agents"
        installed = sorted(p.name for p in dst.glob("*.md"))
        assert installed == _agent_names()

    def test_includes_the_three_plugin_only_agents(self, install_mod, fake_home):
        install_mod.copy_agent_templates(REPO_ROOT)
        dst = fake_home / ".claude" / "agents"
        for name in ("debate-advocate.md", "debate-critic.md", "team-member.md"):
            assert (dst / name).exists(), f"{name} (plugin-only) not installed"

    def test_installed_templates_do_not_isolate(self, install_mod, fake_home):
        """No installed template sets `isolation` (task 2bbea7f7, user ruling 2026-11-28).

        A template-level worktree sends every dispatch into a fresh harness worktree:
        the worktree named in the brief is refused, a nested dispatch is isolated a
        second time, and the harness refuses commands that cd to a runtime path
        before running git. The dispatcher names the worktree instead.
        """
        install_mod.copy_agent_templates(REPO_ROOT)
        assert _isolating_templates(fake_home / ".claude" / "agents") == []

    def test_update_replaces_the_releases_isolating_templates(self, install_mod, fake_home, monkeypatch):
        """The update chain replaces every template v1.17.1 installed with `isolation`.

        v1.17.1 shipped 20 templates with `isolation: worktree`; their bytes are in the
        template ledger, so the update retires or refreshes them all.
        """
        dst = fake_home / ".claude" / "agents"
        dst.mkdir()
        for template in RELEASE_AGENTS.glob("*.md"):
            (dst / template.name).write_bytes(template.read_bytes())
        assert len(_isolating_templates(dst)) == 20, "seeded the release install"
        # Hooks and MCP registration have their own tests; here they would touch the real CLI.
        monkeypatch.setattr(install_mod, "register_global_mcp", lambda *_a, **_k: None)
        monkeypatch.setattr(install_mod, "switch_hook_chains", _all_switched)

        _load(REPO_ROOT / "scripts" / "update.py", "update_under_test")._refresh_install_surface(
            REPO_ROOT, install_mod, [fake_home / ".claude"])

        assert _isolating_templates(dst) == []
        assert sorted(p.name for p in dst.glob("*.md")) == _agent_names()
        for template in PLUGIN_AGENTS.glob("*.md"):
            assert (dst / template.name).read_bytes() == template.read_bytes(), template.name


    def test_update_leaves_the_assets_of_a_folder_whose_chain_did_not_switch(self, install_mod, fake_home,
                                                                              monkeypatch):
        """Design §3.5: code first, assets after. A folder whose hook chain failed to switch keeps its older
        templates (no newer asset meets the older hooks), is named, and makes the update incomplete."""
        dst = fake_home / ".claude" / "agents"
        dst.mkdir()
        for template in RELEASE_AGENTS.glob("*.md"):
            (dst / template.name).write_bytes(template.read_bytes())
        before = {path.name: path.read_bytes() for path in dst.iterdir()}
        monkeypatch.setattr(install_mod, "register_global_mcp", lambda *_a, **_k: None)
        monkeypatch.setattr(install_mod, "switch_hook_chains", lambda *_a, **_k: {})

        _load(REPO_ROOT / "scripts" / "update.py", "update_under_test")._refresh_install_surface(
            REPO_ROOT, install_mod, [fake_home / ".claude"])

        assert {path.name: path.read_bytes() for path in dst.iterdir()} == before
        assert [message for message in install_mod.FAILED if str(fake_home / ".claude") in message]


def _all_switched(_project_root: Path, folders: list[Path]) -> dict:
    """``install.switch_hook_chains`` with every folder's chain switched and nothing to finish."""
    return {folder: SimpleNamespace(finish=lambda: None) for folder in folders}


# ---------------------------------------------------------------------------
# verify_installation — skills/commands checks
# ---------------------------------------------------------------------------

def _asset_line(config: Path) -> str:
    """The start of verify_installation's one line for skills, commands and loop.md (``_asset_check``)."""
    return f"{config}/ skills, commands and loop.md ("


class TestVerifyInstallation:
    """One ledger-based line covers skills, commands and loop.md (design D6), replacing the per-folder lines."""

    def test_verify_passes_after_full_asset_copy(self, install_mod, fake_home, capsys):
        install_mod.copy_agent_templates(REPO_ROOT)
        _install_assets(install_mod)
        capsys.readouterr()

        install_mod.verify_installation(REPO_ROOT)

        shipped = len(ledgers.shipped_assets(REPO_ROOT / "plugin"))
        assert f"  [OK] {_asset_line(fake_home / '.claude')}{shipped}/{shipped} present)\n" in capsys.readouterr().out

    def test_verify_flags_missing_skills(self, install_mod, fake_home, capsys):
        # Commands and loop.md but NOT skills: the asset line fails and names a missing skill file.
        install_mod.copy_commands(REPO_ROOT)
        install_mod.install_loop_md(REPO_ROOT)
        capsys.readouterr()

        assert install_mod.verify_installation(REPO_ROOT) is False

        line = next(line for line in capsys.readouterr().out.splitlines() if _asset_line(fake_home / ".claude") in line)
        assert line.startswith("  [FAIL] ") and "; missing: skills/" in line, line

    def test_verify_asset_check_states(self, install_mod, fake_home):
        """``_asset_check`` -> (label, ok, required): all present OK; the user's edit warns, named; missing fails."""
        config = fake_home / ".claude"
        shipped = len(ledgers.shipped_assets(REPO_ROOT / "plugin"))
        _install_assets(install_mod)
        assert install_mod._asset_check(REPO_ROOT, config) == (
            f"{_asset_line(config)}{shipped}/{shipped} present)", True, False)

        (config / "commands" / "os-status.md").write_bytes(USERS_BYTES)
        label, ok, required = install_mod._asset_check(REPO_ROOT, config)
        assert (ok, required) == (False, False) and f"left alone: {config / 'commands' / 'os-status.md'}:" in label

        (config / "loop.md").unlink()
        label, ok, required = install_mod._asset_check(REPO_ROOT, config)
        assert (ok, required) == (False, True) and f"({shipped - 1}/{shipped} present); missing: loop.md" in label


# ---------------------------------------------------------------------------
# uninstall — by the asset ledger: the OS's bytes go, the user's stay and are named
# ---------------------------------------------------------------------------

def _install_assets(install_mod) -> None:
    install_mod.copy_skills(REPO_ROOT)
    install_mod.copy_commands(REPO_ROOT)
    install_mod.install_loop_md(REPO_ROOT)


def _uninstall_assets(uninstall_mod, *, dry_run: bool = False) -> None:
    uninstall_mod.remove_skills(dry_run=dry_run)
    uninstall_mod.remove_commands(dry_run=dry_run)
    uninstall_mod.remove_loop_md(dry_run=dry_run)


def _files(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(folder.rglob("*")) if path.is_file()}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestUninstall:
    def test_removes_every_installed_asset_and_nothing_else(self, install_mod, uninstall_mod, fake_home):
        config = fake_home / ".claude"
        _install_assets(install_mod)
        (config / "skills" / "lark-doc").mkdir()
        (config / "skills" / "lark-doc" / "SKILL.md").write_text("third party", encoding="utf-8")
        (config / "commands" / "user-custom.md").write_text("keep", encoding="utf-8")

        _uninstall_assets(uninstall_mod)

        assert _files(config) == {"skills/lark-doc/SKILL.md": b"third party", "commands/user-custom.md": b"keep"}
        assert sorted(path.name for path in (config / "skills").iterdir()) == ["lark-doc"], "emptied skill folders go"

    def test_keeps_and_names_what_the_user_changed_or_added(self, install_mod, uninstall_mod, fake_home, capsys):
        config = fake_home / ".claude"
        _install_assets(install_mod)
        mine = {
            config / "skills" / "os-workflow" / "SKILL.md": b"USER EDIT",
            config / "skills" / "meeting-facilitate" / "templates" / "mine.md": b"MINE",
            config / "commands" / "os-status.md": b"USER EDIT",
            # Design S4: keeping the template's first line no longer makes an edited loop.md the OS's.
            config / "loop.md": b"ai-team-os-loop-template v1\nMY OWN LOOP PROMPT",
        }
        for path, data in mine.items():
            path.write_bytes(data)
        capsys.readouterr()

        _uninstall_assets(uninstall_mod)

        out = capsys.readouterr().out
        assert {path: path.read_bytes() for path in mine} == mine
        for path in mine:
            assert f"[KEEP]   {path}:" in out
        assert _files(config) == {path.relative_to(config).as_posix(): data for path, data in mine.items()}

    def test_never_deletes_through_a_link(self, install_mod, uninstall_mod, fake_home, tmp_path, capsys):
        """The OS's own bytes behind the user's link stay: the link is the user's arrangement."""
        config = fake_home / ".claude"
        _install_assets(install_mod)
        elsewhere = tmp_path / "dotfiles"
        shutil.copytree(config / "skills" / "os-channel", elsewhere / "os-channel")
        shutil.rmtree(config / "skills" / "os-channel")
        (config / "skills" / "os-channel").symlink_to(elsewhere / "os-channel", target_is_directory=True)
        (config / "commands" / "os-help.md").rename(elsewhere / "os-help.md")
        (config / "commands" / "os-help.md").symlink_to(elsewhere / "os-help.md")
        before = _files(elsewhere)
        capsys.readouterr()

        _uninstall_assets(uninstall_mod)

        out = capsys.readouterr().out
        assert _files(elsewhere) == before
        assert (config / "skills" / "os-channel").is_symlink() and (config / "commands" / "os-help.md").is_symlink()
        assert f"{config / 'skills' / 'os-channel'} is your own link" in out
        assert f"{config / 'commands' / 'os-help.md'} is your own link" in out

    def test_older_and_retired_versions_go_by_the_ledger(self, install_mod, uninstall_mod, fake_home, tmp_path):
        """What the tree's ledger lists is the OS's, whatever the tree still ships; other bytes stay."""
        tree = tmp_path / "tree" / "plugin"
        (tree / "commands").mkdir(parents=True)
        (tree / "commands" / "os-a.md").write_bytes(b"new\n")
        (tree / "config").mkdir()
        (tree / "config" / "asset-ledger.json").write_text(json.dumps({
            "active": {"commands/os-a.md": sorted([_sha256(b"new\n"), _sha256(b"old\n")])},
            "retired": {"commands/os-gone.md": [_sha256(b"gone\n")], "commands/os-kept.md": [_sha256(b"x\n")]},
        }), encoding="utf-8")
        commands = fake_home / ".claude" / "commands"
        commands.mkdir()
        for name, data in {"os-a.md": b"old\n", "os-gone.md": b"gone\n", "os-kept.md": b"mine\n"}.items():
            (commands / name).write_bytes(data)
        uninstall_mod._installer()  # this checkout's installer, loaded before the uninstaller reads the other tree
        uninstall_mod.ROOT = tree.parent

        uninstall_mod.remove_commands(dry_run=False)

        assert _files(commands) == {"os-kept.md": b"mine\n"}

    def test_dry_run_removes_nothing(self, install_mod, uninstall_mod, fake_home):
        config = fake_home / ".claude"
        _install_assets(install_mod)
        before = _files(config)

        _uninstall_assets(uninstall_mod, dry_run=True)

        assert _files(config) == before


# ---------------------------------------------------------------------------
# install_loop_md — lives in the root install.py (the single install path)
# ---------------------------------------------------------------------------

class TestLoopMd:
    def test_source_template_carries_sentinel(self, install_mod):
        # No longer an install criterion (the asset ledger decides, S4); the asset backup's manifest still reads it.
        assert install_mod.LOOP_TEMPLATE_SENTINEL in PLUGIN_LOOP_MD.read_text("utf-8")

    def test_installs_when_absent(self, install_mod, fake_home):
        install_mod.install_loop_md(REPO_ROOT)
        dst = fake_home / ".claude" / "loop.md"
        assert dst.exists()
        assert install_mod.LOOP_TEMPLATE_SENTINEL in dst.read_text("utf-8")

    def test_refreshes_a_ledger_version_and_keeps_an_edit_under_the_sentinel(self, install_mod, fake_home, capsys):
        """Design D6 and S4: the ledger decides, the first-line sentinel no longer does.

        Replaces "a loop.md starting with the sentinel is ours to overwrite": an older
        template the ledger records is refreshed; the user's text under that line is kept and named.
        """
        dst = fake_home / ".claude" / "loop.md"
        older = _ledger_version("loop.md")
        sentinel_line = older.splitlines(keepends=True)[0]
        assert install_mod.LOOP_TEMPLATE_SENTINEL.encode() in sentinel_line, "the older template carried the sentinel"
        dst.write_bytes(older)
        install_mod.install_loop_md(REPO_ROOT)
        assert dst.read_bytes() == PLUGIN_LOOP_MD.read_bytes()

        edited = sentinel_line + b"MY OWN LOOP PROMPT\n"
        dst.write_bytes(edited)
        capsys.readouterr()
        install_mod.install_loop_md(REPO_ROOT)
        assert dst.read_bytes() == edited
        assert f"[KEEP] {dst}:" in capsys.readouterr().out

    def test_preserves_user_customized(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text("MY OWN LOOP PROMPT", encoding="utf-8")  # no sentinel
        install_mod.install_loop_md(REPO_ROOT)
        assert dst.read_text("utf-8") == "MY OWN LOOP PROMPT"

    def test_uninstall_removes_our_template(self, install_mod, uninstall_mod, fake_home):
        install_mod.install_loop_md(REPO_ROOT)
        uninstall_mod.remove_loop_md(dry_run=False)
        assert not (fake_home / ".claude" / "loop.md").exists()

    def test_uninstall_preserves_user_customized(self, uninstall_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text("MY OWN LOOP PROMPT", encoding="utf-8")
        uninstall_mod.remove_loop_md(dry_run=False)
        assert dst.exists()


# ---------------------------------------------------------------------------
# register_hooks — rebuilds our chain, never touches anybody else's
# ---------------------------------------------------------------------------

def _settings(home: Path) -> dict:
    return json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))


def _chain(home: Path) -> Path:
    return home / ".claude" / "hooks" / "ai-team-os"


def _is_stub(path: Path) -> bool:
    return hook_versions.sha256(path.read_bytes()) in hook_versions.STUB_SHA256


def _registration(runtime: Path, script: str, arg: str = "") -> dict:
    """A settings.json hook entry as an earlier installer wrote it: ``script`` at the chain root ``runtime``."""
    text = f'"/py" "{runtime}/{script}"'
    return {"type": "command", "command": f"{text} {arg}" if arg else text, "timeout": 5}


def _assert_retired_gone(home: Path, names: list[str]) -> None:
    """Design §3.4: a retired entry is no longer registered, and at the chain root it is absent or an entry stub."""
    commands = _commands(home)
    for name in names:
        assert not any(name in command for command in commands), f"{name} still registered"
        path = _chain(home) / name
        assert not path.exists() or _is_stub(path), f"{name} left at the chain root in its old bytes"


def _commands(home: Path) -> list[str]:
    return [
        hook.get("command", "")
        for groups in _settings(home).get("hooks", {}).values()
        for group in groups
        for hook in group.get("hooks", [])
    ]


class TestRegisterHooks:
    def test_registers_the_full_surface(self, install_mod, fake_home):
        install_mod.register_hooks(REPO_ROOT)
        registered = _settings(fake_home)["hooks"]
        expected_events = {event for event, _m, _e in install_mod.HOOK_SURFACE}
        assert set(registered) == expected_events
        # The four events the source install used to be missing entirely. The CC
        # task hook moved from TaskCreated to TaskCompleted in v1.11 (the bridge
        # became a completion-time ledger) — the point of the assertion is that
        # the source path still carries the task hook, whatever it is hung on.
        for event in ("TaskCompleted", "UserPromptSubmit", "PermissionDenied", "PreCompact"):
            assert event in registered

    def test_matchers_match_the_manifest_split(self, install_mod, fake_home):
        install_mod.register_hooks(REPO_ROOT)
        groups = _settings(fake_home)["hooks"]["PreToolUse"]
        by_matcher = {g.get("matcher", ""): g for g in groups}
        # send_event keeps full telemetry; workflow_reminder stays on its own tools.
        assert any("send_event.py" in h["command"] for h in by_matcher["*"]["hooks"])
        narrow = by_matcher["Agent|Bash|Edit|Write|Workflow"]["hooks"]
        assert any("workflow_reminder.py" in h["command"] for h in narrow)

    def test_idempotent(self, install_mod, fake_home):
        install_mod.register_hooks(REPO_ROOT)
        first = _commands(fake_home)
        install_mod.register_hooks(REPO_ROOT)
        second = _commands(fake_home)
        assert sorted(first) == sorted(second)
        assert len(second) == len(set(second)), "duplicate hook commands after re-run"

    def test_preserves_foreign_hooks(self, install_mod, fake_home):
        """Third-party hooks — including ones sitting in our runtime dir — survive.

        The runtime dir also hosts hooks from other branches of this project and
        the user's own guards; a path-substring purge would delete them silently.
        """
        runtime = fake_home / ".claude" / "hooks" / "ai-team-os"
        settings_path = fake_home / ".claude" / "settings.json"
        settings_path.write_text(json.dumps({"hooks": {"PreToolUse": [{
            "matcher": "Bash",
            "hooks": [
                {"type": "command", "command": "/Users/x/.claude/hooks/prod-guard.sh"},
                {"type": "command", "command": f'"/py" "{runtime}/mail_reminder.py" PreToolUse'},
            ],
        }]}}), encoding="utf-8")

        install_mod.register_hooks(REPO_ROOT)

        commands = _commands(fake_home)
        assert any("prod-guard.sh" in c for c in commands)
        assert any("mail_reminder.py" in c for c in commands)

    def test_drops_stale_entries_of_our_own(self, install_mod, fake_home):
        """A previous install's wrong matcher/timeout is replaced, not duplicated."""
        runtime = fake_home / ".claude" / "hooks" / "ai-team-os"
        settings_path = fake_home / ".claude" / "settings.json"
        settings_path.write_text(json.dumps({"hooks": {"PreToolUse": [{
            "matcher": "*",
            "hooks": [
                {"type": "command",
                 "command": f'"/py" "{runtime}/workflow_reminder.py" PreToolUse',
                 "timeout": 3},
                {"type": "command", "command": f'"/py" "{runtime}/task_completed_gate.py"'},
            ],
        }]}}), encoding="utf-8")

        install_mod.register_hooks(REPO_ROOT)

        commands = _commands(fake_home)
        assert not any("task_completed_gate.py" in c for c in commands), "retired hook survived"
        wf = [c for c in commands if "workflow_reminder.py" in c and c.endswith("PreToolUse")]
        assert len(wf) == 1
        groups = _settings(fake_home)["hooks"]["PreToolUse"]
        stale = [g for g in groups if g.get("matcher") == "*"
                 and any("workflow_reminder" in h["command"] for h in g["hooks"])]
        assert not stale, "workflow_reminder still registered under the '*' matcher"

    def test_a_flat_chains_retired_entry_is_stubbed_and_kept_in_the_legacy_version(self, install_mod, fake_home):
        """Design §3.2-3.5 and D7: replaces "copy_hook_scripts deletes a retired runtime copy".

        The first switch to version folders keeps the flat chain's files as a legacy
        version (the rollback target) and turns its entries, the retired one included,
        into stubs; every current entry runs from the version CURRENT names.
        """
        runtime = _chain(fake_home)
        runtime.mkdir(parents=True)
        (runtime / "task_completed_gate.py").write_bytes(b"# retired\n")

        install_mod.register_hooks(REPO_ROOT)

        assert install_mod.FAILED == []
        _assert_retired_gone(fake_home, ["task_completed_gate.py"])
        versions = runtime / hook_versions.VERSIONS
        current = (runtime / hook_versions.CURRENT).read_text(encoding="utf-8").strip()
        for name in install_mod.HOOK_SCRIPTS:
            assert _is_stub(runtime / name), f"{name} is not an entry stub"
            assert (versions / current / name).read_bytes() == (REPO_ROOT / "plugin" / "hooks" / name).read_bytes()
        legacy = [folder for folder in versions.iterdir() if folder.name != current]
        assert len(legacy) == 1 and (legacy[0] / "task_completed_gate.py").read_bytes() == b"# retired\n"

    def test_update_clears_the_2026_09_23_retirements(self, install_mod, fake_home):
        """A machine installed before 2026-09-23 loses exactly the retired registrations.

        Seeds settings.json and the runtime dir the way the previous installer left
        them, then runs the update chain's two hook steps as scripts/update.py does
        (switch every folder's chain, then finish: registration and pruning; design D3).
        The PostToolUse group that only held workflow_reminder disappears; its
        PreToolUse entry and send_event's TaskCompleted telemetry stay. The retired
        files at the chain root are stubs or gone, never left running in old bytes.
        """
        config = fake_home / ".claude"
        runtime = _chain(fake_home)
        runtime.mkdir(parents=True)
        for name in ("cc_task_bridge.py", "meeting_ecosystem_writeback.py"):
            (runtime / name).write_text("# previous release", encoding="utf-8")

        cmd = functools.partial(_registration, runtime)

        (config / "settings.json").write_text(json.dumps({"hooks": {
            "PreToolUse": [{"matcher": "Agent|Bash|Edit|Write|Workflow",
                            "hooks": [cmd("workflow_reminder.py", "PreToolUse")]}],
            "PostToolUse": [
                {"matcher": "Agent|Bash|Edit|Write|Workflow",
                 "hooks": [cmd("workflow_reminder.py", "PostToolUse")]},
                {"matcher": "mcp__ai-team-os__meeting_conclude",
                 "hooks": [cmd("meeting_ecosystem_writeback.py")]},
            ],
            "TaskCompleted": [{"hooks": [cmd("cc_task_bridge.py"), cmd("send_event.py", "TaskCompleted")]}],
        }}), encoding="utf-8")

        install_mod.switch_hook_chains(REPO_ROOT, [config])[config].finish()

        assert install_mod.FAILED == []
        hooks = _settings(fake_home)["hooks"]
        commands = _commands(fake_home)
        assert not any("cc_task_bridge.py" in c for c in commands)
        assert not any("meeting_ecosystem_writeback.py" in c for c in commands)
        assert not any("workflow_reminder.py" in c and c.endswith("PostToolUse") for c in commands)
        post_matchers = {g.get("matcher", "") for g in hooks["PostToolUse"]}
        assert "Agent|Bash|Edit|Write|Workflow" not in post_matchers, "empty group left behind"
        assert "mcp__ai-team-os__meeting_conclude" not in post_matchers
        assert sum(c.endswith("workflow_reminder.py\" PreToolUse") for c in commands) == 1
        completed = [h["command"] for g in hooks["TaskCompleted"] for h in g["hooks"]]
        assert len(completed) == 1 and completed[0].endswith('send_event.py" TaskCompleted')
        _assert_retired_gone(fake_home, ["cc_task_bridge.py", "meeting_ecosystem_writeback.py"])

    def test_update_clears_the_turn_end_guard(self, install_mod, fake_home):
        """v1.19.0: a mention wakes an idle session itself, so the guard that made it arm a watcher goes.

        An update removes both of the guard's registrations the installer wrote (Stop and
        UserPromptSubmit user-prompt), and the module form its settings example taught,
        while the other hooks on those two events stay exactly once.
        """
        config = fake_home / ".claude"
        runtime = _chain(fake_home)
        runtime.mkdir(parents=True)
        (runtime / "turn_end_guard.py").write_text("# previous release", encoding="utf-8")

        cmd = functools.partial(_registration, runtime)

        (config / "settings.json").write_text(json.dumps({"hooks": {
            "Stop": [
                {"hooks": [cmd("send_event.py", "Stop"), cmd("turn_end_guard.py")]},
                {"hooks": [{"type": "command", "command": "python3 -m aiteam.hooks.turn_end_guard", "timeout": 5}]},
            ],
            "UserPromptSubmit": [{"hooks": [
                cmd("context_tracker.py"), cmd("channel_unread.py", "leader-cc"),
                cmd("turn_end_guard.py", "user-prompt"), cmd("agent_watermark.py", "user-prompt"),
            ]}],
        }}), encoding="utf-8")

        install_mod.switch_hook_chains(REPO_ROOT, [config])[config].finish()

        assert install_mod.FAILED == []
        commands = _commands(fake_home)
        assert not any("turn_end_guard" in c for c in commands), "a guard registration survived the update"
        for kept in ('send_event.py" Stop', 'context_tracker.py"', 'channel_unread.py" leader-cc',
                     'agent_watermark.py" user-prompt'):
            assert sum(c.endswith(kept) for c in commands) == 1, f"{kept} is not registered exactly once"
        _assert_retired_gone(fake_home, ["turn_end_guard.py"])

    def test_retired_hooks_are_gone_from_every_registration_surface(self, install_mod):
        """Retired means absent from both manifests and both hook trees, never half-retired."""
        manifest = (REPO_ROOT / "plugin" / "hooks" / "hooks.json").read_text(encoding="utf-8")
        surface = {s for _e, _m, entries in install_mod.HOOK_SURFACE for s, _a, _t in entries}
        for name in install_mod.RETIRED_HOOK_SCRIPTS:
            assert name not in manifest, f"{name} still in hooks.json"
            assert name not in surface, f"{name} still in HOOK_SURFACE"
            for tree in ("plugin/hooks", "src/aiteam/hooks"):
                assert not (REPO_ROOT / tree / name).exists(), f"{tree}/{name} still shipped"
        post = json.loads(manifest)["hooks"]["PostToolUse"]
        assert not any("workflow_reminder.py" in h["command"] for g in post for h in g["hooks"])


# ---------------------------------------------------------------------------
# single install path — the retired scripts/install.py must stay buried
# ---------------------------------------------------------------------------

class TestSingleInstallPath:
    def test_scripts_installer_is_gone(self):
        """Deleted 2026-07-27 (batch 5).

        It had been a no-op redirect since 2026-07-22, but its HOOK_EVENTS table
        was still a second, silently drifting registration surface — it described
        an OS with different events and matchers than plugin/hooks/hooks.json.
        Resurrecting it re-opens exactly that drift.
        """
        assert not (REPO_ROOT / "scripts" / "install.py").exists()

    def test_updater_delegates_the_install_surface_to_installer(self):
        """scripts/update.py must not keep its own hook-file list, copy loops or chain logic (it fell behind once).

        The hook steps are install.py's two-phase switch (design D3): every folder's chain
        switched by ``switch_hook_chains``, then each one's ``finish`` (registration, pruning).
        """
        text = (REPO_ROOT / "scripts" / "update.py").read_text(encoding="utf-8")
        for step in ("source_config_dirs", "switch_hook_chains", "register_global_mcp", "copy_agent_templates",
                     "copy_skills", "copy_commands", "install_loop_md"):
            assert f"install_mod.{step}(" in text, step
        assert ".finish()" in text, "update.py no longer finishes the switched chains"
        assert "send_event.py" not in text, "update.py re-grew a hardcoded hook list"
        assert "shutil" not in text, "update.py re-grew its own copy loop"
        assert "hook_versions" not in text and "managed_paths" not in text, "update.py re-grew its own chain logic"

    def test_updater_delegates_the_python_package_to_installer(self):
        """One pip path for install and update: the updater's own copy never retried past PEP 668."""
        text = (REPO_ROOT / "scripts" / "update.py").read_text(encoding="utf-8")
        assert "install_mod.install_python_package(" in text
        assert '"pip"' not in text, "update.py re-grew its own pip call"
