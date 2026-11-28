"""AI Team OS — installer asset-distribution tests.

Covers the skills/commands/agents distribution added so the independent
(source) install path ships the same assets as the marketplace plugin.
Regression guard for the 2026-07-22 gap: uninstalling the plugin dropped the
/os-* skills and commands entirely because install.py never distributed them,
and agents came from the 22-file .claude/agents instead of the 25-file
plugin/agents superset.

HOME points at tmp_path (and CLAUDE_CONFIG_DIR is unset), so the installer and
uninstaller resolve the default config folder there, through the same path
section (hook_core) they use on a real machine.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLUGIN_SKILLS = REPO_ROOT / "plugin" / "skills"
PLUGIN_COMMANDS = REPO_ROOT / "plugin" / "commands"
PLUGIN_AGENTS = REPO_ROOT / "plugin" / "agents"
PLUGIN_LOOP_MD = REPO_ROOT / "plugin" / "loop.md"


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
    monkeypatch.setenv("HOME", str(home))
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


def _with_isolation(text: str) -> str:
    """The template as a release that shipped `isolation: worktree` installed it."""
    lines = [line for line in text.splitlines(keepends=True) if not line.startswith("isolation:")]
    model = next(i for i, line in enumerate(lines) if line.startswith("model:"))
    lines.insert(model + 1, "isolation: worktree\n")
    return "".join(lines)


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

    def test_update_overwrites(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "skills" / "os-workflow"
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text("STALE", encoding="utf-8")

        install_mod.copy_skills(REPO_ROOT, overwrite=True)

        assert (dst / "SKILL.md").read_text(encoding="utf-8") != "STALE"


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

    def test_update_overwrites(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "commands"
        dst.mkdir(parents=True)
        (dst / "os-status.md").write_text("STALE", encoding="utf-8")

        install_mod.copy_commands(REPO_ROOT, overwrite=True)

        assert (dst / "os-status.md").read_text(encoding="utf-8") != "STALE"

    def test_removes_retired_commands_on_install_and_update(self, install_mod, fake_home):
        """A command deleted from plugin/commands/ must not linger from an older install."""
        dst = fake_home / ".claude" / "commands"
        dst.mkdir(parents=True)
        for name in install_mod.RETIRED_COMMAND_FILES:
            (dst / name).write_text("LEFT OVER FROM OLD VERSION", encoding="utf-8")
        (dst / "user-custom.md").write_text("keep", encoding="utf-8")

        install_mod.copy_commands(REPO_ROOT, overwrite=False)
        for name in install_mod.RETIRED_COMMAND_FILES:
            assert not (dst / name).exists(), f"retired command {name} survived fresh install"

        for name in install_mod.RETIRED_COMMAND_FILES:
            (dst / name).write_text("LEFT OVER AGAIN", encoding="utf-8")
        install_mod.copy_commands(REPO_ROOT, overwrite=True)
        for name in install_mod.RETIRED_COMMAND_FILES:
            assert not (dst / name).exists(), f"retired command {name} survived update"
        assert (dst / "user-custom.md").exists(), "unrelated command wrongly removed"


# ---------------------------------------------------------------------------
# copy_agent_templates — must use plugin/agents (25 superset)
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

    def test_update_overwrites_templates_installed_with_isolation(self, install_mod, fake_home, monkeypatch):
        """The update chain replaces every template a previous release installed with `isolation`."""
        dst = fake_home / ".claude" / "agents"
        dst.mkdir()
        for template in PLUGIN_AGENTS.glob("*.md"):
            (dst / template.name).write_text(_with_isolation(template.read_text(encoding="utf-8")),
                                             encoding="utf-8")
        assert len(_isolating_templates(dst)) == len(_agent_names()), "seeded old install"
        # Hooks and MCP registration have their own tests; here they would touch the real CLI.
        monkeypatch.setattr(install_mod, "register_global_mcp", lambda *_a, **_k: None)
        monkeypatch.setattr(install_mod, "register_hooks", lambda *_a, **_k: None)

        _load(REPO_ROOT / "scripts" / "update.py", "update_under_test")._refresh_install_surface(
            REPO_ROOT, install_mod)

        assert _isolating_templates(dst) == []
        for template in PLUGIN_AGENTS.glob("*.md"):
            assert (dst / template.name).read_bytes() == template.read_bytes(), template.name


# ---------------------------------------------------------------------------
# verify_installation — skills/commands checks
# ---------------------------------------------------------------------------

class TestVerifyInstallation:
    def test_verify_passes_after_full_asset_copy(self, install_mod, fake_home, capsys):
        install_mod.copy_agent_templates(REPO_ROOT)
        install_mod.copy_skills(REPO_ROOT)
        install_mod.copy_commands(REPO_ROOT)

        install_mod.verify_installation(REPO_ROOT)
        out = capsys.readouterr().out
        # Skills / commands lines name the config folder and are OK when all present.
        config = fake_home / ".claude"
        assert f"[OK] {config / 'skills'}/" in out
        assert f"[OK] {config / 'commands'}/" in out

    def test_verify_flags_missing_skills(self, install_mod, fake_home, capsys):
        # Copy commands but NOT skills → skills check must not be OK.
        install_mod.copy_commands(REPO_ROOT)
        install_mod.verify_installation(REPO_ROOT)
        out = capsys.readouterr().out
        assert f"[FAIL] {fake_home / '.claude' / 'skills'}/" in out

    def test_verify_assets_helper_counts(self, install_mod, fake_home):
        install_mod.copy_skills(REPO_ROOT)
        ok, detail = install_mod._verify_assets_present(
            PLUGIN_SKILLS,
            fake_home / ".claude" / "skills",
            lambda p: [d.name for d in p.iterdir() if d.is_dir()],
            lambda dst, name: (dst / name / "SKILL.md").exists(),
        )
        assert ok is True
        assert detail == f"{len(_skill_names())}/{len(_skill_names())} present"


# ---------------------------------------------------------------------------
# uninstall — removal + drift guard
# ---------------------------------------------------------------------------

class TestUninstall:
    def test_remove_skills(self, uninstall_mod, fake_home):
        skills = fake_home / ".claude" / "skills"
        for name in uninstall_mod.SKILL_NAMES:
            (skills / name).mkdir(parents=True)
            (skills / name / "SKILL.md").write_text("x", encoding="utf-8")
        # An unrelated third-party skill must be preserved.
        (skills / "lark-doc").mkdir(parents=True)

        uninstall_mod.remove_skills(dry_run=False)

        for name in uninstall_mod.SKILL_NAMES:
            assert not (skills / name).exists()
        assert (skills / "lark-doc").exists(), "unrelated skill wrongly removed"

    def test_remove_commands(self, uninstall_mod, fake_home):
        commands = fake_home / ".claude" / "commands"
        commands.mkdir(parents=True)
        for name in uninstall_mod.COMMAND_FILES:
            (commands / name).write_text("x", encoding="utf-8")
        (commands / "user-custom.md").write_text("keep", encoding="utf-8")

        uninstall_mod.remove_commands(dry_run=False)

        for name in uninstall_mod.COMMAND_FILES:
            assert not (commands / name).exists()
        assert (commands / "user-custom.md").exists()

    def test_remove_commands_also_drops_retired(self, uninstall_mod, fake_home):
        """Older installs may still carry retired commands; uninstall must take them too."""
        commands = fake_home / ".claude" / "commands"
        commands.mkdir(parents=True)
        for name in uninstall_mod.RETIRED_COMMAND_FILES:
            (commands / name).write_text("x", encoding="utf-8")

        uninstall_mod.remove_commands(dry_run=False)

        for name in uninstall_mod.RETIRED_COMMAND_FILES:
            assert not (commands / name).exists(), f"retired command {name} left behind"

    def test_dry_run_removes_nothing(self, uninstall_mod, fake_home):
        skills = fake_home / ".claude" / "skills"
        (skills / "os-workflow").mkdir(parents=True)
        commands = fake_home / ".claude" / "commands"
        commands.mkdir(parents=True)
        (commands / "os-status.md").write_text("x", encoding="utf-8")

        uninstall_mod.remove_skills(dry_run=True)
        uninstall_mod.remove_commands(dry_run=True)

        assert (skills / "os-workflow").exists()
        assert (commands / "os-status.md").exists()


# ---------------------------------------------------------------------------
# drift guards — uninstaller lists must mirror the plugin source
# ---------------------------------------------------------------------------

class TestDriftGuards:
    def test_agent_list_matches_source(self, uninstall_mod):
        assert sorted(uninstall_mod.AGENT_TEMPLATES) == _agent_names()

    def test_skill_list_matches_source(self, uninstall_mod):
        assert sorted(uninstall_mod.SKILL_NAMES) == _skill_names()

    def test_command_list_matches_source(self, uninstall_mod):
        assert sorted(uninstall_mod.COMMAND_FILES) == _command_names()

    def test_retired_command_lists_agree_and_are_gone_from_source(self, install_mod, uninstall_mod):
        """Installer and uninstaller must retire the same commands, none of which still ship."""
        assert sorted(install_mod.RETIRED_COMMAND_FILES) == sorted(uninstall_mod.RETIRED_COMMAND_FILES)
        assert not set(install_mod.RETIRED_COMMAND_FILES) & set(_command_names()), (
            "a retired command is still present in plugin/commands/"
        )


# ---------------------------------------------------------------------------
# install_loop_md — lives in the root install.py (the single install path)
# ---------------------------------------------------------------------------

class TestLoopMd:
    def test_source_template_carries_sentinel(self, install_mod):
        # The overwrite/skip decision hinges on this marker existing in the template.
        assert install_mod.LOOP_TEMPLATE_SENTINEL in PLUGIN_LOOP_MD.read_text("utf-8")

    def test_installs_when_absent(self, install_mod, fake_home):
        install_mod.install_loop_md(REPO_ROOT)
        dst = fake_home / ".claude" / "loop.md"
        assert dst.exists()
        assert install_mod.LOOP_TEMPLATE_SENTINEL in dst.read_text("utf-8")

    def test_overwrites_our_template(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text(f"{install_mod.LOOP_TEMPLATE_SENTINEL}\nSTALE", encoding="utf-8")
        install_mod.install_loop_md(REPO_ROOT)
        assert "STALE" not in dst.read_text("utf-8")

    def test_preserves_user_customized(self, install_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text("MY OWN LOOP PROMPT", encoding="utf-8")  # no sentinel
        install_mod.install_loop_md(REPO_ROOT)
        assert dst.read_text("utf-8") == "MY OWN LOOP PROMPT"

    def test_uninstall_removes_our_template(self, uninstall_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text("ai-team-os-loop-template v1\nx", encoding="utf-8")
        uninstall_mod.remove_loop_md(dry_run=False)
        assert not dst.exists()

    def test_uninstall_preserves_user_customized(self, uninstall_mod, fake_home):
        dst = fake_home / ".claude" / "loop.md"
        dst.write_text("MY OWN LOOP PROMPT", encoding="utf-8")
        uninstall_mod.remove_loop_md(dry_run=False)
        assert dst.exists()


# ---------------------------------------------------------------------------
# register_hooks — rebuilds our chain, never touches anybody else's
# ---------------------------------------------------------------------------

def _settings(home: Path) -> dict:
    import json
    return json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))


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
        import json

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
        import json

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

    def test_removes_retired_runtime_copies(self, install_mod, fake_home):
        runtime = fake_home / ".claude" / "hooks" / "ai-team-os"
        runtime.mkdir(parents=True)
        stale = runtime / "task_completed_gate.py"
        stale.write_text("# retired", encoding="utf-8")

        install_mod.copy_hook_scripts(REPO_ROOT)

        assert not stale.exists()
        for name in install_mod.HOOK_SCRIPTS:
            assert (runtime / name).exists(), f"{name} not distributed"

    def test_update_clears_the_2026_09_23_retirements(self, install_mod, fake_home):
        """A machine installed before 2026-09-23 loses exactly the retired registrations.

        Seeds settings.json and the runtime dir the way the previous installer left
        them, then runs the update chain's two hook steps (scripts/update.py
        delegates both to install.py). The PostToolUse group that only held
        workflow_reminder disappears; its PreToolUse entry and send_event's
        TaskCompleted telemetry stay.
        """
        import json

        runtime = fake_home / ".claude" / "hooks" / "ai-team-os"
        runtime.mkdir(parents=True)
        for name in ("cc_task_bridge.py", "meeting_ecosystem_writeback.py"):
            (runtime / name).write_text("# previous release", encoding="utf-8")

        def cmd(script: str, arg: str = "") -> dict:
            text = f'"/py" "{runtime}/{script}"'
            return {"type": "command", "command": f"{text} {arg}" if arg else text, "timeout": 5}

        (fake_home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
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

        install_mod.copy_hook_scripts(REPO_ROOT)
        install_mod.register_hooks(REPO_ROOT)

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
        assert not (runtime / "cc_task_bridge.py").exists()
        assert not (runtime / "meeting_ecosystem_writeback.py").exists()

    def test_retired_hooks_are_gone_from_every_registration_surface(self, install_mod):
        """Retired means absent from both manifests and both hook trees, never half-retired."""
        import json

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
        """scripts/update.py must not keep its own hook-file list or copy loops (it fell behind once)."""
        text = (REPO_ROOT / "scripts" / "update.py").read_text(encoding="utf-8")
        for step in ("register_hooks", "register_global_mcp", "copy_agent_templates", "copy_skills",
                     "copy_commands", "install_loop_md"):
            assert f"install_mod.{step}(" in text, step
        assert "send_event.py" not in text, "update.py re-grew a hardcoded hook list"
        assert "shutil" not in text, "update.py re-grew its own copy loop"

    def test_updater_delegates_the_python_package_to_installer(self):
        """One pip path for install and update: the updater's own copy never retried past PEP 668."""
        text = (REPO_ROOT / "scripts" / "update.py").read_text(encoding="utf-8")
        assert "install_mod.install_python_package(" in text
        assert '"pip"' not in text, "update.py re-grew its own pip call"
