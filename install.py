#!/usr/bin/env python3
"""AI Team OS one-click installer."""
import functools
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable

# 版本门卫必须先于任何含 PEP 604 注解（X | Y）的 def——Python <3.10 在 def 时
# 即抛 TypeError，放在 main() 里的检查永远执行不到（macOS 自带 3.9.6 首当其冲）。
if sys.version_info < (3, 11):  # noqa: UP036
    _v = ".".join(str(x) for x in sys.version_info[:3])
    print(f"[FAIL] Python 3.11+ required, got {_v} - try: python3 install.py")
    sys.exit(1)

from pathlib import Path

# Marker in the first line of plugin/loop.md. The installer no longer decides by it (the
# asset ledger does, design D6); the asset backup's manifest still reads it from here.
LOOP_TEMPLATE_SENTINEL = "ai-team-os-loop-template"

MCP_SERVER_NAME = "ai-team-os"


@functools.cache
def _hook_core():
    """The path section every hook and the package share (src/aiteam/hooks/hook_core.py), by path.

    The installer is standard library only and runs before aiteam is importable,
    so it loads the one definition from this checkout instead of spelling paths
    itself. Every location is resolved again on each call: only the module is kept.
    """
    import importlib.util

    path = Path(__file__).resolve().parent / "src" / "aiteam" / "hooks" / "hook_core.py"
    spec = importlib.util.spec_from_file_location("_aiteam_install_hook_core", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def _template_ledger():
    """The agent template ledger module (src/aiteam/services/agent_template_ledger.py), by path.

    Standard library only, like this installer: it decides which installed
    templates are the OS's own bytes, so install, update and uninstall agree.
    """
    import importlib.util

    path = Path(__file__).resolve().parent / "src" / "aiteam" / "services" / "agent_template_ledger.py"
    spec = importlib.util.spec_from_file_location("_aiteam_install_template_ledger", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def _config_dir() -> Path:
    """The Claude Code config folder this run installs into (docs/config-dir-compat-design.md §4.2)."""
    return _hook_core().cc_config_dir()


def utf8_output() -> None:
    """Print UTF-8 whatever the console: a pipe on Windows defaults to the ANSI code page, which has no Chinese.

    A path or a message it cannot encode would otherwise end the run with a traceback
    halfway through (Claude Code's own shell runs the installer through a pipe).
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


# From the moment this file is loaded: it runs as the installer, or an updater loads it (this
# release's, or an earlier one's that has just pulled it and prints through its functions),
# or the uninstaller does.
utf8_output()


def apply_config_dir(config_dir: str | None) -> None:
    """``--config-dir``: install into this Claude Code config folder instead of the session's.

    Applied as CLAUDE_CONFIG_DIR for this process and everything it starts (the
    claude CLI included), so every step resolves the same folder through the path
    section. Naming the default folder drops the variable: the sessions using it
    run without one and read the global config file next to it, not inside it.
    The folder must exist: a mistyped path would otherwise become a new, empty
    config folder that no session reads.
    """
    if not config_dir:
        return
    chosen = os.path.abspath(os.path.expanduser(config_dir))
    if not os.path.isdir(chosen):
        print(f"[ERROR] --config-dir {chosen} does not exist. Name an existing Claude Code config folder "
              "(start Claude Code with CLAUDE_CONFIG_DIR set to it once, or create it), then run again.")
        raise SystemExit(2)
    if chosen == os.path.abspath(os.path.expanduser(_hook_core().CC_DEFAULT_CONFIG_DIR)):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
    else:
        os.environ["CLAUDE_CONFIG_DIR"] = chosen


def print_install_target() -> None:
    """Say up front where this run writes: the config folder, its global config file, the data directory."""
    core = _hook_core()
    origin = "CLAUDE_CONFIG_DIR" if os.environ.get("CLAUDE_CONFIG_DIR", "").strip() else "default"
    resolution = core.resolve_data_dir()
    print(f"[..] Install target: Claude Code config folder {core.cc_config_dir()} ({origin})")
    print(f"     global config {core.cc_global_config()}; OS data directory {resolution.path} ({resolution.mode})")


def source_version(project_root: Path) -> str:
    """__version__ of this checkout (src/aiteam/__init__.py), read as text; "unknown" when unreadable."""
    init = project_root / "src" / "aiteam" / "__init__.py"
    try:
        for line in init.read_text(encoding="utf-8").splitlines():
            if line.startswith("__version__"):
                return line.split("=")[1].strip().strip('"').strip("'")
    except (OSError, IndexError):
        pass
    return "unknown"


def prepare_data_dir() -> Path | None:
    """Step 5: resolve the OS data directory and create it only when nothing exists anywhere.

    docs/config-dir-compat-design.md §5.2. A legacy directory is used where it
    is (moving it is a later update's job); with two databases the canonical one
    is used and both are named; data left elsewhere (a moved Claude Code config
    folder) is never shadowed by a new empty directory. None means "do not go on".
    """
    core = _hook_core()
    resolution, created = core.create_data_dir_if_absent()
    if resolution.mode == "missing":
        print("[FAIL] OS data directory not found, and an earlier one was left elsewhere:")
        for candidate in resolution.evidence:
            if candidate.state != "absent":
                print(f"       {candidate.path} ({candidate.state})")
        print(f"       Move that folder to {resolution.path} (or set AITEAM_DATA_DIR to it), then run")
        print("       install.py again. Nothing was created, so the old data cannot be shadowed.")
        return None
    label = {"env": "AITEAM_DATA_DIR", "canonical": "", "legacy": "legacy location, used in place",
             "conflict": "two databases found, using this one"}[resolution.mode]
    print(f"[OK] Data directory: {resolution.path}" + (" (created)" if created else "")
          + (f" ({label})" if label else ""))
    if resolution.mode == "conflict":
        for candidate in resolution.evidence:
            if candidate.state == "database":
                print(f"[WARN]   {candidate.path}: {candidate.db_size} bytes, user_version "
                      f"{candidate.user_version}")
        print("[WARN] Keep one of them; run aiteam paths to compare. Nothing was merged or removed.")
    return resolution.path


def check_command(cmd: str) -> bool:
    """Check if a command is available."""
    return shutil.which(cmd) is not None


def run(args: list[str], cwd: str | None = None, **kwargs) -> subprocess.CompletedProcess:
    """Run subprocess, print friendly error on failure."""
    try:
        return subprocess.run(
            args, cwd=cwd, check=True,
            shell=(sys.platform == "win32" and args[0] in ("npm", "npx")),
            **kwargs,
        )
    except subprocess.CalledProcessError as e:
        print(f"[FAIL] Command failed: {' '.join(args)}")
        raise SystemExit(1) from e
    except FileNotFoundError:
        print(f"[FAIL] Command not found: {args[0]}")
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Hook registration surface
# ---------------------------------------------------------------------------
# PROCESS_HOOKS is the single source of truth for the hooks that run a process, and
# must stay 1:1 with plugin/hooks/hooks.json (event set, matcher, script, arg and
# timeout). scripts/check_invariants.sh I8 machine-checks the two against each
# other - before that check existed the two paths shipped two different OSes
# (the source path was missing TaskCreated / UserPromptSubmit / PermissionDenied /
# PreCompact entirely, and matched PreToolUse hooks with the wrong matcher).
#
# Only a hook that must work without the service runs a process. Every other event Claude
# Code posts to the service: those entries come from http_hooks.HTTP_HOOKS, and
# ``registrations`` puts the two together.
#
# auto_install.py is deliberately absent: it is the plugin's self-heal entry and
# must never enter the installed chain (it would re-register the chain from
# inside the chain). I8 whitelists it as plugin-only.
#
# Entry form: (event, matcher, [(script, arg, timeout), ...]); matcher "" means
# the group carries no matcher key at all, matching the plugin manifest.
PROCESS_HOOKS: list[tuple[str, str, list[tuple[str, str, int]]]] = [
    ("SessionStart", "", [
        ("session_bootstrap.py", "", 15),
        ("send_event.py", "SessionStart", 5),
    ]),
    # On resume and fork CC drops a SessionStart batch that holds nothing new,
    # notice line included; this one-line tick is new on every start, so the
    # batch (and the line) survives while the repeated briefing is still deduped.
    ("SessionStart", "resume|fork", [
        ("session_bootstrap.py", "resume-tick", 5),
    ]),
]

# Every script the source install distributes, derived from the surface above so
# a new hook can never be registered without being copied.
PROCESS_HOOK_SCRIPTS: tuple[str, ...] = tuple(
    dict.fromkeys(script for _e, _m, entries in PROCESS_HOOKS for script, _a, _t in entries)
)

# Modules the registered hooks import from their own directory. They are not
# hooks (nothing registers them), but a hook copied without them loses every
# user-visible line it would show. I22 checks that every such import is listed.
# A plain literal: the stale-copies notice reads it without running this file.
HOOK_SUPPORT_MODULES: tuple[str, ...] = (
    "user_notice.py",  # the single exit for user-visible hook lines
    "hook_core.py",    # the one cleaner for quoted text injected into model context
    "hook_delivery.py",  # the one classified, ledgered POST to /api/hooks/event (I25)
    "managed_paths.py",   # the one link rule for every write and delete (design D8)
    "hook_versions.py",   # version folders, CURRENT, stubs: what the chain removal runs from beside itself
    "http_hooks.py",      # the hooks Claude Code posts to the service, and what keeps them from arriving
    "brief_text.py",      # the brief's text, which the service delivers too (aiteam.api.turns)
    "chain_orphan.py",    # is this chain left behind by a removed plugin
    "session_facts.py",   # what the session-start hook leaves for the service
    # No longer registered: Claude Code posts their events to the service, which answers with
    # the same functions (aiteam.api.turns, aiteam.api.cc_tool_followups). Sessions opened
    # before the update still run them until they restart.
    "inject_subagent_context.py",
    "context_tracker.py",
    "channel_unread.py",
    "agent_watermark.py",
    "permission_denied_recovery.py",
    "pre_compact_save.py",
    "deep_review_link.py",
    # No longer registered either: the service judges tool calls (aiteam.api.cc_tool_guard). Sessions
    # opened before the update still run it; it asks the service and prints the answer.
    "workflow_reminder.py",
)

# Hooks that were retired from the manifest. Their runtime copies and settings.json
# entries are actively removed on install/update — otherwise a retired hook keeps
# firing forever on every machine that ever installed it.
RETIRED_HOOK_SCRIPTS: tuple[str, ...] = (
    "task_completed_gate.py",   # retired 2026-07-27: CC task ids are ints, OS ids UUIDs
    "pipeline_gate.py",         # retired with the pipeline subsystem
    "autopilot_auto_stop.py",
    # retired 2026-09-23: the host no longer offers the TaskCreate checklist tool,
    # so the bridge that mirrored finished CC tasks onto the OS wall has nothing
    # left to mirror
    "cc_task_bridge.py",
    # retired 2026-09-23: its PostToolUse stdout never reached the model; the
    # ecosystem writeback hint now rides in the meeting_conclude result instead
    "meeting_ecosystem_writeback.py",
    # retired in v1.19.0 with the watcher it made the session arm: a mention now
    # wakes an idle session itself (docs/wake-layer-relocation-design.md §9.2)
    "turn_end_guard.py",
)

# What releases up to v1.19.0 registered, every hook a process. This release installs
# nothing from it. Two readers need it:
#
# * The v1.19.0 desktop app updates itself with the code it already has. That code reads
#   HOOK_SURFACE, HOOK_SCRIPTS and RETIRED_HOOK_SCRIPTS of the new release, and one of its
#   own hooks missing from them stops the whole update. With all of them here it leaves the
#   processes registered, and they go on working until this release's own code next changes
#   the profile (connect, repair, update) and registers the http hooks instead.
# * desktop/claude_chain.py tells by it which hooks of an older install to take out.
#
# A process hook that a later release stops registering moves to the added rows. Delete the
# block, and the other uses of the two names, with the first release that no longer updates
# a v1.19.0 desktop app.
HOOK_SURFACE: list[tuple[str, str, list[tuple[str, str, int]]]] = [
    *PROCESS_HOOKS,
    ("PreToolUse", "Agent|Bash|Edit|Write|Workflow", [("workflow_reminder.py", "PreToolUse", 5)]),
    ("SubagentStart", "", [("inject_subagent_context.py", "", 10)]),
    ("UserPromptSubmit", "", [("context_tracker.py", "", 5), ("channel_unread.py", "leader-cc", 5),
                              ("agent_watermark.py", "user-prompt", 5)]),
    ("PermissionDenied", "", [("permission_denied_recovery.py", "", 5)]),
    ("PreCompact", "", [("pre_compact_save.py", "", 10)]),
    ("PostCompact", "", [("pre_compact_save.py", "PostCompact", 10)]),
    *((event, "", [("send_event.py", event, 5)]) for event in (
        "SubagentStart", "SubagentStop", "TaskCompleted", "TaskCreated", "TeammateIdle", "SessionEnd", "Stop",
        "PostCompact", "WorktreeRemove")),
    *((event, "*", [("send_event.py", event, 5)]) for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure")),
    ("PostToolUse", "*", [("agent_watermark.py", "post-tool", 5)]),
    ("PostToolUse", "mcp__ai-team-os__report_save", [("deep_review_link.py", "", 5)]),
]
HOOK_SCRIPTS: tuple[str, ...] = tuple(
    dict.fromkeys(script for _e, _m, entries in HOOK_SURFACE for script, _a, _t in entries)
)

# Slash commands retired from plugin/commands/. The installers no longer decide by this
# list: the asset ledger (plugin/config/asset-ledger.json, design D6) records every
# command ever shipped, and an install removes a retired one only while it holds bytes
# the OS shipped. The asset backup's manifest still reads it from here.
RETIRED_COMMAND_FILES: tuple[str, ...] = (
    "os-init.md",   # retired 2026-09-14: it wrote aiteam.yaml, which nothing reads
    "os-watcher.md",  # retired in v1.19.0: it muted the turn-end guard, retired with it
)

RUNTIME_HOOKS_DIRNAME = "ai-team-os"

# Files a flat chain held that this release does not install. Only the first switch to version
# folders and the removal of a chain read this (design D7: the flat root is taken over by name).
PLUGIN_CHAIN_FILES: tuple[str, ...] = (
    # A chain the plugin synced: the removal entry, and a stale copy of the self-heal entry some machines hold (W4).
    "uninstall_main_chain.py", "auto_install.py",
    # A checkout between v1.17.1 and version folders: the guards, now the service's own (aiteam.services.tool_guard).
    "branch_claim.py", "teardown_guard.py",
)

# Set when a step could not do its part (a registration file it may not or cannot write);
# the run goes on with the rest and main() / the updater end with exit code 1.
FAILED: list[str] = []

# The released updater reloads install.py after pulling, but keeps its original
# update.py. It switches all folders first and calls record_install once per folder.
_update_folders: tuple[Path, ...] = ()
_editable_before_pip: tuple[str, int] | None = None


@functools.cache
def _hook_versions():
    """The hook folders' version store (src/aiteam/hooks/hook_versions.py), by path; it brings managed_paths.

    docs/atomic-install-design.md §3.4: version folders, CURRENT, entry stubs and the
    registration merge have one implementation, shared with the plugin's self-heal,
    E11 and the Codex adapter. Every write this installer makes goes through its
    ``managed_paths``: nothing at or under the user's link is written or deleted.
    """
    import importlib.util

    path = Path(__file__).resolve().parent / "src" / "aiteam" / "hooks" / "hook_versions.py"
    spec = importlib.util.spec_from_file_location("_aiteam_install_hook_versions", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _managed():
    return _hook_versions().managed_paths


def _http_hooks():
    """The hooks Claude Code posts to the service (src/aiteam/hooks/http_hooks.py), as the version store loaded it."""
    return _hook_versions().http_hooks


@functools.cache
def _cc_version() -> str:
    """This machine's Claude Code version, asked once per run; "" when it cannot be told."""
    return _http_hooks().cc_version()


def _fail(message: str) -> None:
    print(f"[FAIL] {message}")
    FAILED.append(message)


def _is_our_hook(command: str) -> bool:
    """True only for hook commands this installer owns: a current, shipped or retired hook script, by name.

    The installer's, the uninstaller's and the asset manifest's test; which script a command
    runs, in every spelling an OS installer wrote, is ``hook_versions.hook_script``.
    """
    return _hook_versions().hook_script(command, RUNTIME_HOOKS_DIRNAME) in (
        *PROCESS_HOOK_SCRIPTS, *HOOK_SUPPORT_MODULES, *RETIRED_HOOK_SCRIPTS)


def hook_release(project_root: Path, *, version: str | None = None):
    """The hook files this checkout installs as one version: the entries and the modules they load."""
    return _hook_versions().Release.from_folder(
        project_root / "plugin" / "hooks", PROCESS_HOOK_SCRIPTS + HOOK_SUPPORT_MODULES, PROCESS_HOOK_SCRIPTS,
        version or source_version(project_root))


def _quoted(value: Path | str) -> str:
    """Double-quoted, forward slashes: survives spaces, and the shell still expands ${...} inside."""
    return f'"{str(value).replace(chr(92), "/")}"'


def hook_command(script: str, arg: str = "", *, python: Path | None = None) -> str:
    """The settings.json command for one main-chain script.

    ``"<this interpreter>" "<runtime dir>/<script>" [arg]``, with the runtime dir
    spelled by the path section (``${CLAUDE_CONFIG_DIR:-...}`` on POSIX, the
    absolute path on Windows). Byte-identical to auto_install's commands, so the
    plugin self-heal path and this installer can never double-register the chain.
    The commands never change with a version: the stub under each name runs the
    version CURRENT names.
    """
    command = f"{_quoted(python or sys.executable)} {_quoted(_hook_core().cc_main_chain_command_dir() + '/' + script)}"
    return f"{command} {arg}" if arg else command


def desktop_owns_config() -> bool:
    """Whether this source installer must defer to the desktop app for this profile."""
    core = _hook_core()
    return (core.chain_owner() or {}).get("installed_by") == "package"


def require_source_config() -> bool:
    if not desktop_owns_config():
        return True
    _fail("The desktop app owns this Claude Code profile. Manage its connection in the desktop app.")
    return False


class ChainUpdate:
    """One config folder's hook chain on its way to this checkout's version (design §3.5)."""

    def __init__(self, project_root: Path) -> None:
        core = _hook_core()
        self.config = core.cc_config_dir()
        self.chain = core.cc_main_chain_dir()
        self.release = hook_release(project_root)
        self.owner = {"installed_by": "source", "baseline": str(project_root), "version": self.release.version}
        self.plan = _hook_versions().plan(self.config, self.chain, self.release, installed_by="source",
                                          known=(*HOOK_SUPPORT_MODULES, *PLUGIN_CHAIN_FILES),
                                          retired=RETIRED_HOOK_SCRIPTS)
        self.done = None

    def prepare(self) -> bool:
        """Steps 0 to 3: the version folder, the new stubs, the owner record; nothing that runs changes yet."""
        if not require_source_config():
            return False
        if self.plan.refusal:
            _fail(f"Hook chain not installed: {self.plan.refusal}")
            return False
        try:
            self.done = _hook_versions().prepare(self.plan, owner=self.owner)
        except (OSError, RuntimeError) as exc:
            _fail(f"Hook chain not installed: {exc} (CURRENT was not switched; the previous version keeps running)")
            return False
        return True

    def switch(self) -> bool:
        """Step 4: CURRENT names the new version (one atomic replace); False when it was not switched."""
        if not require_source_config():
            return False
        try:
            _hook_versions().commit(self.plan, self.done)
        except (OSError, RuntimeError) as exc:
            _fail(f"Hook chain not switched: {exc} (the previous version keeps running)")
            return False
        files = len(self.release.files)
        if self.plan.legacy is not None:
            print(f"[OK] Migrated the hook chain to versioned layout: {len(self.plan.legacy.files)} existing "
                  f"files kept as versions/{self.plan.legacy.name}/ (rollback target)")
        if self.plan.switch:
            print(f"[OK] Hook chain: {self.plan.current or 'none'} -> {self.plan.name} ({files} files"
                  f"{'; previous kept' if self.plan.previous else ''}) in {self.chain}")
        else:
            print(f"[OK] Hook chain: {self.plan.name} already current ({files} files) in {self.chain}")
        for line in self.done.kept:
            print(f"[KEEP] {line}")
        return True

    def finish(self) -> None:
        """Steps 5 and 7: the registration, then the old versions."""
        if register_settings():
            removed = _hook_versions().prune(self.config, self.chain)
            for line in removed.kept:
                print(f"[KEEP] {line}")
            if removed.versions:
                print(f"[OK] Removed {len(removed.versions)} old "
                      f"version{'s' if len(removed.versions) > 1 else ''}: {', '.join(removed.versions)}")


def registrations(command: Callable[[str, str], str], api_url: str,
                  cc_version: str) -> list[tuple[str, str, str, str, dict]]:
    """Every hook this checkout registers: (event, matcher, script, arg, handler as settings.json holds it).

    ``command(script, arg)`` spells a process. An http hook, left out where ``cc_version`` has
    none, goes by the script and arg of the process it replaced.
    """
    http, handler = _http_hooks(), _hook_versions().command_handler
    rows = [(event, matcher, script, arg, handler(command(script, arg), timeout))
            for event, matcher, entries in PROCESS_HOOKS for script, arg, timeout in entries]
    if not http.too_old(cc_version):
        rows += [(event, matcher, http.REPLACED_SCRIPT, event, posted)
                 for event, matcher, (posted,) in http.entries(api_url, command)]
    return rows


def _surface_commands() -> list[tuple[str, str, list[dict]]]:
    """The registration of this install, as ``hook_versions.merge_registration`` takes it."""
    return [(event, matcher, [handler]) for event, matcher, _script, _arg, handler
            in registrations(hook_command, _hook_core()._get_api_url(), _cc_version())]


def register_settings() -> bool:
    """Step 5: rebuild this installer's entries in settings.json (§3.8); False when it was not written as needed.

    Our own entries are rebuilt from _surface_commands on every run (a matcher or timeout
    change lands, retired hooks disappear, absolute-path commands of older installs
    become the ``${CLAUDE_CONFIG_DIR:-...}`` form); every hook we do not own stays where
    it was. An unreadable settings.json is never rewritten; one at the user's link is
    not written either, and what to add by hand is printed instead.
    """
    if not require_source_config():
        return False
    hv = _hook_versions()
    config = _hook_core().cc_config_dir()
    surface, counts = _surface_commands(), {}

    def change(settings: dict) -> dict:
        merged, counts["added"], dropped = hv.merge_registration(settings, surface, _is_our_hook)
        counts["removed"] = len(dropped)
        return merged

    outcome = hv.update_json(config, config / "settings.json", change, key="hooks", backup=hv.backup_suffix(),
                             manual=lambda _old, new: json.dumps({"hooks": new.get("hooks", {})}, indent=2,
                                                                 ensure_ascii=False))
    hooks = sum(len(handlers) for _e, _m, handlers in surface)
    if outcome.state == "unchanged":
        print(f"[OK] Registration unchanged ({hooks} hooks) in {outcome.path}")
    elif outcome.state == "written":
        print(f"[OK] Registered {hooks} hook(s) across {len({event for event, _m, _x in surface})} event(s) into "
              f"{outcome.path} (replaced {counts['removed']} previous entr{'y' if counts['removed'] == 1 else 'ies'}"
              f"{f'; backup {outcome.backup.name}' if outcome.backup else ''})")
    elif outcome.state == "linked":
        _fail(outcome.reason)
        print("       Put this hooks section into the file it points to (replacing the ai-team-os entries):")
        print(outcome.manual)
        return False
    else:
        _fail(f"Hooks not registered: {outcome.reason}")
        return False
    http = _http_hooks()
    for line in http.undelivered(http.read_settings(outcome.path), config, _cc_version()).values():
        print(f"[WARN] {line}")
    return True


def register_hooks(project_root: Path) -> None:
    """Install this checkout's hook chain into the config folder and register it (design §3.5, one root).

    The name and signature are what earlier releases' updaters call after pulling
    (v1.17.1's update.py, still in memory, calls register_hooks(project_root)). The
    files land in a new version folder, CURRENT is switched in one atomic replace,
    the registration is rebuilt, and only then are old versions removed. The chain's
    owner record says it is this source install's.
    """
    update = ChainUpdate(project_root)
    if update.prepare() and update.switch():
        update.finish()


def source_config_dirs(project_root: Path) -> list[Path]:
    """Design D3: the config folders an update switches, this session's first.

    Every other config folder the install registry says this checkout installed, kept
    only when its owner record on disk still says so (source, this checkout): a record
    is history, the folder may have moved or been taken over since.
    """
    core, hv = _hook_core(), _hook_versions()
    found = [core.cc_config_dir()]
    for record in core.install_records():
        folder = record.get("config_dir")
        if (record.get("host"), record.get("kind"), record.get("baseline")) != ("cc", "source", str(project_root)) \
                or not isinstance(folder, str) or not os.path.isdir(folder):
            continue
        token = core.bind_cc_config_dir(Path(folder))
        try:
            owner = hv.owner_record(Path(folder), core.cc_main_chain_dir())
        finally:
            core.unbind_cc_config_dir(token)
        if (owner.get("installed_by"), owner.get("baseline")) == ("source", str(project_root)) \
                and all(not os.path.samefile(folder, known) for known in found if os.path.isdir(known)):
            found.append(Path(folder))
    return found


def switch_hook_chains(project_root: Path, folders: list[Path]) -> dict[Path, ChainUpdate]:
    """Design D3: prepare every folder's chain first (steps 0 to 3), then switch them one after another.

    The time folders sharing one data directory run different versions shrinks from
    whole installs to a few file replaces. Returns the chains that were switched; the
    caller then finishes each (registration, assets, cleanup) with that folder selected.
    """
    global _update_folders
    _update_folders = tuple(folders)
    prepared = {}
    for folder in folders:
        apply_config_dir(str(folder))
        update = ChainUpdate(project_root)
        if update.prepare():
            prepared[folder] = update
    switched = {}
    for folder, update in prepared.items():
        apply_config_dir(str(folder))
        if update.switch():
            switched[folder] = update
    if len(folders) > 1:
        print(f"[OK] Switched {len(switched)}/{len(folders)}")
    return switched


def rollback_hooks() -> bool:
    """``--rollback``: point this config folder's hook chain back at its previous version (design D5)."""
    if not require_source_config():
        return False
    hv, core = _hook_versions(), _hook_core()
    config, chain = core.cc_config_dir(), core.cc_main_chain_dir()
    try:
        before, after = hv.rollback(config, chain)
    except (OSError, RuntimeError) as exc:
        print(f"[FAIL] {exc}")
        return False
    print(f"[OK] Hook chain rolled back: {before} -> {after}")
    manifest = hv.read_manifest(config, chain, before)
    print(f"[WARN] Skills, commands, agent templates and the aiteam package are still "
          f"{manifest.version if manifest else before}. For a full rollback: check out the old version, "
          "then run python3 install.py --update --offline")
    return True


def copy_agent_templates(project_root: Path, overwrite: bool | None = None) -> list:
    """Bring the config folder's agents/ in line with plugin/agents, touching only the OS's own bytes.

    plugin/agents is the plugin's own set, so a source install and a plugin install
    run the same templates; never .claude/agents, which holds this repo's composed
    project versions. Ownership comes from the template ledger
    (plugin/config/agent-template-ledger.json, every version the OS ever shipped):

    * shipped and missing: installed;
    * an older shipped version: refreshed; the current one: left alone;
    * a retired template still in the bytes the OS shipped: removed;
    * any other bytes under a shipped or retired name (the user edited it, or wrote
      their own file with that name): kept, and named in the output.

    First install and update behave the same; ``overwrite`` is accepted and ignored
    for the updaters of earlier releases (v1.17.1's update.py, still in memory when
    it reloads this file after pulling, passes ``overwrite=True``). A link or a
    folder under a template name is the user's and is never followed. Without a
    readable ledger only missing templates are installed and nothing is replaced
    or removed.
    Returns the classified copies (aiteam.services.agent_template_ledger.InstalledCopy).
    """
    ledgers = _template_ledger()
    plugin = project_root / "plugin"
    config = _config_dir()
    source = ledgers.shipped_tree(plugin).agents
    if not source.is_dir():
        print(f"[SKIP] No agent templates found in {source}/")
        return []
    copies, warning = ledgers.classify_install_templates(config, plugin)
    if warning is not None:
        print(f"[WARN] {warning}: installing missing templates only, replacing and removing nothing")
    ledgers.apply_copies(config, copies)
    _report_copies(copies, "Agent templates", config / "agents", "agent template(s)")
    return copies


def _report_copies(copies: list, label: str, where: Path, noun: str) -> None:
    """Print the copies left alone and the installation tally."""
    ledgers = _template_ledger()
    for tag, text in ledgers.kept_lines(copies, noun):
        print(f"[{tag}] {text}")
    tally = ledgers.counts(copies)
    print(f"[OK] {label} → {where}: {tally['missing']} installed, {tally['stale']} refreshed, "
          f"{tally['current']} current, {tally['retired']} retired removed, "
          f"{tally['modified'] + tally['retired_modified'] + tally['linked'] + tally['unknown']} left as they are")


def _template_check(project_root: Path, config: Path) -> tuple[str, bool, bool]:
    """verify_installation's (label, ok, required) for agents/: the installer's own states (design §10.4 B).

    The tree's lookup (``shipped_tree``) says whether its own set is complete; an
    incomplete one fails the install with that sentence. A shipped template that is
    missing fails it too. One at the user's link or one that cannot be read is named
    and only warned about: the installer left it alone, and a retry would do the same.
    """
    ledgers = _template_ledger()
    tree = ledgers.shipped_tree(project_root / "plugin")
    agents = config / "agents"
    if tree.problem:
        return f"{agents}/ templates: {tree.problem}", False, True
    copies = [copy for copy in ledgers.classify(agents, tree.agents, ledgers.load(tree.ledger), root=config)
              if copy.shipped is not None]
    state = ledgers.CopyState
    missing = sum(1 for copy in copies if copy.state is state.MISSING)
    aside = [copy for copy in copies if copy.state in (state.LINKED, state.UNKNOWN)]
    label = f"{agents}/ templates ({len(copies) - missing}/{len(copies)} present)"
    if aside:
        label += "; left alone: " + "; ".join(text for _tag, text in ledgers.kept_lines(aside))
    return label, missing == 0, bool(missing) or not aside


def _sync_assets(project_root: Path, folder: str, label: str) -> list:
    """Bring the config folder's copies of one kind of fixed-path asset in line with plugin/, by the asset ledger.

    Design D6 (docs/atomic-install-design.md §3.7): skills, commands and loop.md are
    found by Claude Code at fixed paths, so they are written file by file, by the same
    action table as the agent templates: missing installed, an older OS version
    refreshed, the current one left alone, a retired one still in OS bytes removed;
    anything else under a shipped name (edited, the user's own file, a link, a folder)
    kept and named. Without a readable ledger only missing files are installed.
    ``folder``: "skills/", "commands/" or "loop.md" (the path prefix under the config folder).
    """
    ledgers = _template_ledger()
    config = _config_dir()
    classified, warning = ledgers.classify_install_assets(config, project_root / "plugin")
    if warning is not None:
        print(f"[WARN] {warning}: installing missing {label} only, replacing and removing nothing")
    copies = [copy for copy in classified if copy.name.startswith(folder)]
    ledgers.apply_copies(config, copies)
    _report_copies(copies, label.capitalize(), config / folder.rstrip("/"), label)
    return copies


def copy_skills(project_root: Path, overwrite: bool = False) -> list:
    """The config folder's skills/<name>/ trees (Claude Code reads <config>/skills/<name>/SKILL.md), by the ledger.

    ``overwrite`` is accepted and ignored: first install and update follow the same
    ownership rule (earlier releases' updaters pass ``overwrite=True``).
    """
    return _sync_assets(project_root, "skills/", "skill file(s)")


def copy_commands(project_root: Path, overwrite: bool = False) -> list:
    """The config folder's commands/*.md (Claude Code's user-level slash commands), by the ledger.

    A command retired from plugin/commands is removed while it still holds bytes the OS
    shipped. ``overwrite`` is accepted and ignored, as for ``copy_skills``.
    """
    return _sync_assets(project_root, "commands/", "command(s)")


def install_loop_md(project_root: Path) -> list:
    """The OS ``/loop`` maintenance prompt in the config folder's loop.md, by the ledger.

    session_bootstrap.py tells every session the maintenance prompt lives in its config
    folder's loop.md. A loop.md the user changed (sentinel line or not) is kept and named.
    """
    return _sync_assets(project_root, "loop.md", "/loop prompt(s)")


# Plugin identity as it appears in CC's own records: the key is
# "<plugin>@<marketplace>", so the marketplace part is matched by prefix.
PLUGIN_KEY_PREFIX = "ai-team-os@"

# plugin_install_state() results.
PLUGIN_ENABLED = "enabled"          # explicitly enabled, its MCP server is already loaded
PLUGIN_PRESENT_UNKNOWN = "present"  # installed, but no explicit enable/disable on record
PLUGIN_ABSENT = "absent"            # not installed


def _read_json(path: Path) -> dict:
    """Read a JSON object, or return an empty dict for anything unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def plugin_install_state() -> str:
    """Report whether the ai-team-os CC plugin is already active in the target config folder.

    The plugin ships its own MCP server entry. Registering the source install
    globally on top of an enabled plugin loads the same server twice, so the
    two install paths have to see each other.

    Enablement needs an explicit ``true`` in settings.json ``enabledPlugins``:
    a plugin can be installed and switched off, and reading "installed" as
    "active" would skip the registration that such a setup depends on. When a
    plugin is installed with no explicit entry, say so and keep registering -
    a duplicate server is a far smaller problem than no server at all.
    """
    config = _config_dir()
    enabled = _read_json(config / "settings.json").get("enabledPlugins")
    if isinstance(enabled, dict):
        for key, value in enabled.items():
            if isinstance(key, str) and key.startswith(PLUGIN_KEY_PREFIX) and value is True:
                return PLUGIN_ENABLED

    installed = _read_json(config / "plugins" / "installed_plugins.json")
    plugins = installed.get("plugins")
    if isinstance(plugins, dict):
        for key in plugins:
            if isinstance(key, str) and key.startswith(PLUGIN_KEY_PREFIX):
                return PLUGIN_PRESENT_UNKNOWN

    return PLUGIN_ABSENT


def _mcp_registered(global_config: Path) -> bool:
    servers = _read_json(global_config).get("mcpServers")
    return isinstance(servers, dict) and MCP_SERVER_NAME in servers


def _default_global_config() -> Path:
    """The global config file of sessions that run without CLAUDE_CONFIG_DIR."""
    return Path(os.path.expanduser(_hook_core().CC_DEFAULT_GLOBAL_CONFIG))


def _register_with_cli(mcp_entry: dict) -> bool:
    """``claude mcp add-json --scope user``; the CLI inherits CLAUDE_CONFIG_DIR (set by apply_config_dir)."""
    try:
        result = subprocess.run(
            ["claude", "mcp", "add-json", "--scope", "user", MCP_SERVER_NAME, json.dumps(mcp_entry)],
            capture_output=True, text=True, timeout=15, env=dict(os.environ),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _merge_server(path: Path, root: Path, mcp_entry: dict) -> object:
    """Merge our server into ``mcpServers`` of one JSON registration file (§3.8); hook_versions.Updated."""
    def change(document: dict) -> dict:
        document["mcpServers"] = {**(document.get("mcpServers") or {}), MCP_SERVER_NAME: mcp_entry}
        return document

    def manual(_old: dict, _new: dict) -> str:
        return json.dumps({"mcpServers": {MCP_SERVER_NAME: mcp_entry}}, indent=2, ensure_ascii=False)

    return _hook_versions().update_json(root, path, change, key="mcpServers", manual=manual)


def _write_global_mcp(global_config: Path, mcp_entry: dict) -> None:
    """Add the server to the global config file directly (merging; an unreadable file or a link is left alone)."""
    try:
        outcome = _merge_server(global_config, global_config.parent, mcp_entry)
    except OSError as exc:
        print(f"[WARN] Could not register global MCP in {global_config}: {exc}")
        return
    if outcome.state in ("written", "unchanged"):
        print(f"[OK] Registered global MCP in {global_config}")
    else:
        print(f"[WARN] Could not register global MCP: {outcome.reason}")
        if outcome.manual:
            print(f"       Add this to the file it points to:\n{outcome.manual}")


def register_global_mcp(project_root: Path, *, force: bool = False) -> None:
    """Register the ai-team-os MCP server in the target config folder's global config file.

    Claude Code loads global MCP servers from its global config file (not from
    settings.json): ``.claude.json`` inside a configured CLAUDE_CONFIG_DIR, next
    to the default folder otherwise (hook_core.cc_global_config). The claude CLI
    is tried first; whether it wrote there is then checked by reading that file,
    since where the CLI writes under CLAUDE_CONFIG_DIR is not documented. When
    the entry is not there it is written directly. Only when that fails too is a
    project-level .mcp.json generated as the fallback.

    Skipped when the CC plugin is already enabled, because the plugin brings
    its own copy of the same MCP server. Pass ``force=True`` (installer flag
    ``--force-mcp``) to register anyway.
    """
    if not require_source_config():
        return
    global_config = _hook_core().cc_global_config()
    state = plugin_install_state()
    if state == PLUGIN_ENABLED and not force:
        print(
            "[SKIP] CC plugin 'ai-team-os' is enabled and already provides this MCP "
            "server - skipping global registration (use --force-mcp to register anyway)"
        )
        return
    if state == PLUGIN_PRESENT_UNKNOWN:
        print(
            "[WARN] CC plugin 'ai-team-os' is installed but not explicitly enabled in "
            "settings.json - registering globally anyway; if you later enable the "
            f"plugin, remove 'ai-team-os' from {global_config} to avoid two servers"
        )

    mcp_entry = {
        "command": sys.executable,
        "args": ["-m", "aiteam.mcp.server"],
    }
    if _register_with_cli(mcp_entry) and _mcp_registered(global_config):
        print(f"[OK] Registered global MCP via 'claude mcp add-json --scope user' (verified in {global_config})")
    elif _mcp_registered(global_config):
        print(f"[OK] Global MCP 'ai-team-os' already in {global_config}")
    else:
        _write_global_mcp(global_config, mcp_entry)

    # Only generate project-level .mcp.json if global registration failed
    if not _mcp_registered(global_config):
        print("[WARN] Global MCP registration failed, falling back to project-level .mcp.json")
        _write_project_mcp_json(project_root)


def _write_project_mcp_json(project_root: Path) -> None:
    """Merge our server into the checkout's .mcp.json as fallback when global registration fails (§3.8).

    Only our ``mcpServers`` key is written; whatever else the file holds stays.
    """
    mcp_json = project_root / ".mcp.json"
    # sys.executable, not bare "python": this fallback fires exactly when
    # global registration failed — don't stack a venv-hijack risk on top (e2d0fbb).
    entry = {"command": sys.executable, "args": ["-m", "aiteam.mcp.server"],
             "cwd": str(project_root).replace("\\", "/")}
    try:
        outcome = _merge_server(mcp_json, project_root, entry)
    except OSError as exc:
        print(f"[WARN] Could not write {mcp_json}: {exc}")
        return
    if outcome.state in ("written", "unchanged"):
        print(f"[OK] Project-level .mcp.json at {mcp_json} registers {MCP_SERVER_NAME}")
    else:
        print(f"[WARN] Project-level .mcp.json not written: {outcome.reason}")


def verify_installation(project_root: Path) -> bool:
    """Run post-install checks against the config folder this run installed into."""
    print()
    print("Verifying installation...")

    core = _hook_core()
    config = core.cc_config_dir()

    settings_path = config / "settings.json"
    has_hooks = bool(_read_json(settings_path).get("hooks"))
    owner = core.chain_owner() or {}

    # Must be the file register_global_mcp writes, or verify always fails.
    global_config = core.cc_global_config()
    has_global_mcp = _mcp_registered(global_config)

    # Project-level .mcp.json is present if global registration failed (fallback)
    has_project_mcp = (project_root / ".mcp.json").exists()

    # The plugin ships the same MCP server, so exactly one of the two paths
    # should provide it. Both at once means every session loads it twice.
    plugin_state = plugin_install_state()
    plugin_enabled = plugin_state == PLUGIN_ENABLED
    one_mcp_source = not (plugin_enabled and has_global_mcp)
    mcp_source_label = (
        "MCP server registered once ("
        + ("plugin enabled" if plugin_enabled else f"plugin {plugin_state}")
        + ", global "
        + ("present" if has_global_mcp else "absent")
        + ")"
    )

    # (label, ok, required) - a not-required check prints [WARN] instead of
    # [FAIL] and never fails the install.
    checks = [
        # Global registration is what the source install provides; when the
        # plugin is enabled it is deliberately absent, so it is not required.
        (f"Global MCP in {global_config}", has_global_mcp, not plugin_enabled),
        (mcp_source_label, one_mcp_source, False),
        ("Project .mcp.json (fallback)", has_project_mcp, False),
        _template_check(project_root, config),
        _asset_check(project_root, config),
        (f"{settings_path} hooks", has_hooks, True),
        _chain_check(project_root),
        (f"Main chain owner {core.CHAIN_OWNER_FILE} (source)", owner.get("installed_by") == "source", True),
        ("Hook scripts (plugin/hooks/)", (project_root / "plugin" / "hooks" / "send_event.py").exists(), True),
        ("Python package (aiteam) from this checkout", package_problem(project_root) is None, True),
    ]

    all_ok = True
    for label, ok, required in checks:
        status = "[OK]" if ok else ("[FAIL]" if required else "[WARN]")
        print(f"  {status} {label}")
        if not ok and required:
            all_ok = False

    # Another config folder's sessions may use the server too: harmless, worth knowing.
    default_global = _default_global_config()
    if os.path.abspath(default_global) != os.path.abspath(global_config) and _mcp_registered(default_global):
        print(f"  [INFO] {default_global} also registers ai-team-os (another config folder; harmless)")

    return all_ok


def _asset_check(project_root: Path, config: Path) -> tuple[str, bool, bool]:
    """verify_installation's (label, ok, required) for skills, commands and loop.md: the installer's own states.

    A shipped file that is missing fails the install; one the installer left alone (the
    user's edit, link or unreadable file) is named and only warned about.
    """
    ledgers = _template_ledger()
    try:
        ledger = ledgers.load(project_root / "plugin" / ledgers.ASSET_LEDGER_IN_PLUGIN)
    except ledgers.LedgerError as exc:
        return f"Skills, commands and loop.md: {exc}", False, True
    copies = [copy for copy in ledgers.classify_assets(config, project_root / "plugin", ledger)
              if copy.shipped is not None]
    state = ledgers.CopyState
    missing = [copy for copy in copies if copy.state is state.MISSING]
    aside = [copy for copy in copies if copy.state in (state.LINKED, state.UNKNOWN, state.MODIFIED)]
    label = f"{config}/ skills, commands and loop.md ({len(copies) - len(missing)}/{len(copies)} present)"
    if missing:
        label += "; missing: " + ", ".join(copy.name for copy in missing[:5])
    if aside:
        label += "; left alone: " + "; ".join(text for _tag, text in ledgers.kept_lines(aside, "file(s)"))
    return label, not missing and not aside, bool(missing)


def _chain_check(project_root: Path) -> tuple[str, bool, bool]:
    """verify_installation's (label, ok, required) for the hook chain: CURRENT names this checkout's whole version."""
    hv, core = _hook_versions(), _hook_core()
    status = hv.current(core.cc_config_dir(), core.cc_main_chain_dir())
    label = f"Hook chain {core.cc_main_chain_dir()} ({status.name or status.layout}"
    try:
        expected = hook_release(project_root).name
    except OSError as exc:
        return f"{label}): this checkout's hook files cannot be read ({exc})", False, True
    if status.name and status.name != expected:
        label += f", this checkout is {expected}"
    label += f"; previous {status.previous})" if status.previous else ")"
    if status.problems:
        label += ": " + "; ".join(map(str, status.problems[:5]))
    return label, status.whole and status.name == expected, True


# 依赖名 → import 名。通用规则是"剥掉 extras 与版本规格、把 - 换成 _"，
# 全表只有这一条对不上。
_IMPORT_NAME_OVERRIDES = {"pyyaml": "yaml"}


def declared_dependencies(project_root: Path) -> list[tuple[str, str]]:
    """从 pyproject.toml 的 [project].dependencies 读出 [(import 名, pip 规格)]。

    现读而不在代码里抄一份：依赖清单已经有三个安装入口要对齐，再立第四份就多一处
    会腐烂的地方。读不到（文件缺失/格式变了）返回空——校验缺席也好过安装器自己崩。
    """
    import re
    import tomllib

    try:
        data = tomllib.loads((project_root / "pyproject.toml").read_text(encoding="utf-8"))
        specs = data.get("project", {}).get("dependencies", [])
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return []

    pairs: list[tuple[str, str]] = []
    for spec in specs:
        if not isinstance(spec, str) or not spec.strip():
            continue
        # 取到第一个 extras / 版本运算符 / 环境标记之前的部分即为分发名
        name = re.split(r"[\[<>=!~;\s]", spec.strip(), maxsplit=1)[0].lower()
        if not name:
            continue
        module = _IMPORT_NAME_OVERRIDES.get(name, name.replace("-", "_"))
        pairs.append((module, spec.strip()))
    return pairs


def _importable(module: str) -> bool:
    """能否 import。判据只认这个，不认 pip 的返回码——装没装上以能不能用为准。

    在新起的解释器里真 import 一次，与之后拉起 MCP、API 的进程看到的一样：本进程启动后
    pip 新写的 .pth（可编辑安装、首次创建的用户 site）本进程看不见；find_spec 只证明找得到，
    证明不了 import 不炸。aiteam 自身与 pyproject 声明的依赖都走这一个判据。
    """
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import importlib, sys; importlib.import_module(sys.argv[1])", module],
            capture_output=True, timeout=15,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _run_capture(args: list[str], cwd: str | None = None) -> tuple[int, str, str]:
    """跑命令并收走输出，失败不抛——补装是尽力而为，不能拖垮整个安装/更新。"""
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


PEP668_MARKER = "externally-managed-environment"


def pip_install(args: list[str], project_root: Path) -> bool:
    """pip install ``args``; when PEP 668 refuses it, retry once with --break-system-packages.

    Without the retry, users of Homebrew or Debian/Ubuntu system Python never get
    the package or a new dependency installed, and under this repo's venv ban the
    system Python is exactly where OS runs (all four process kinds share it). The
    user ran the installer or updater, so this is the place they asked for.
    A failure that is not PEP 668 is not retried: a retry does not fix a network
    outage, it only makes the user wait twice. The last line of pip's output is
    printed on failure.
    """
    base = [sys.executable, "-m", "pip", "install"]
    code, out, err = _run_capture([*base, *args], cwd=str(project_root))
    if code != 0 and PEP668_MARKER in f"{out}\n{err}":
        print("       解释器带 PEP 668 外部管理标记，改用 --break-system-packages 重试")
        code, out, err = _run_capture([*base, "--break-system-packages", *args], cwd=str(project_root))
    if code != 0:
        tail = [line for line in f"{err}\n{out}".splitlines() if line.strip()]
        if tail:
            print(f"       {tail[-1][:200]}")
    return code == 0


# Run in a new interpreter: what the MCP server will import, and the version pip recorded.
_PACKAGE_PROBE = """
import importlib.metadata, json, aiteam
try:
    dist = importlib.metadata.version("ai-team-os")
except importlib.metadata.PackageNotFoundError:
    dist = None
print(json.dumps({"file": aiteam.__file__, "dist": dist}))
"""


def package_problem(project_root: Path, *, python: Path | None = None) -> str | None:
    """Why the aiteam package the MCP server will import is not this checkout's; None when it is.

    Probed the way Claude Code launches the server (``python -m aiteam.mcp.server``):
    a new interpreter, outside the checkout, without PYTHONPATH. Three things must
    hold: aiteam imports, it is this checkout's src/aiteam (not an old copy in
    site-packages), and pip's record has this checkout's version (a stale record
    also means console scripts from an older [project.scripts]).
    """
    import tempfile

    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    if python and env.get("AITEAM_DESKTOP_ROOT"):
        # The launcher's isolation belongs to the bundled interpreter. Probe
        # the system installation with the same user site its MCP entry uses.
        env.pop("PYTHONNOUSERSITE", None)
    try:
        result = subprocess.run([str(python or sys.executable), "-B", "-c", _PACKAGE_PROBE],
                                capture_output=True, text=True,
                                timeout=30, cwd=tempfile.gettempdir(), env=env)
        info = json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        info = None
    if info is None:
        return "not importable"
    location = Path(info["file"]).resolve().parent
    if not location.is_relative_to((project_root / "src").resolve()):
        return f"imports from {location}, not this checkout"
    expected = source_version(project_root)
    if info["dist"] != expected:
        return f"pip records version {info['dist'] or 'none'}, this checkout is {expected}"
    return None


def _ensure_package(project_root: Path) -> bool:
    """Make the aiteam package this checkout's (pip install -e . when it is not); True when it is."""
    problem = package_problem(project_root)
    if problem is None:
        print("[OK] aiteam 包来自本仓库，版本一致")
        return True
    print(f"[...] aiteam 包：{problem}；从本仓库重装（pip install -e .）")
    if pip_install(["-e", "."], project_root):
        problem = package_problem(project_root)
        if problem is None:
            print("[OK] aiteam 包已从本仓库装好")
            return True
    print(f"[FAIL] aiteam 包：{problem}。MCP 工具起不来，API 也不会被拉起。")
    print(f"       请在 {project_root} 下手动执行:")
    print(f"       {sys.executable} -m pip install --break-system-packages -e .")
    return False


def _verify_declared_dependencies(project_root: Path) -> list[str]:
    """Prove every dependency pyproject declares imports; install the missing ones. Returns what is still missing."""
    deps = declared_dependencies(project_root)
    if not deps:
        print("[WARN] 读不到 pyproject 依赖声明，跳过依赖校验")
        return []

    missing = [(mod, spec) for mod, spec in deps if not _importable(mod)]
    if not missing:
        print(f"[OK] 依赖齐备（{len(deps)} 项声明全部可导入）")
        return []

    specs = [spec for _, spec in missing]
    print(f"[...] {len(specs)} 项声明的依赖不可导入，正在补装: {', '.join(specs)}")
    if pip_install(specs, project_root):
        # 复检：装成功不等于能 import（装错解释器、装了同名不同包都可能）
        still = [spec for mod, spec in missing if not _importable(mod)]
        if not still:
            print("[OK] 缺失依赖已补齐")
            return []
    else:
        still = specs

    print("[FAIL] 以下依赖仍不可用，OS 的部分功能会在调用时报错:")
    for spec in still:
        print(f"       - {spec}")
    print("       请手动执行:")
    # 规格必须带引号：裸写 pkg>=1.0 的 '>' 会被 shell 当成重定向，照抄这条命令的人
    # 得到的是一个名为 "=1.0" 的空文件和一个仍然缺依赖的环境。双引号在 POSIX shell
    # 与 cmd.exe 下都成立。
    quoted = " ".join(f'"{spec}"' for spec in still)
    print(f"       {sys.executable} -m pip install --break-system-packages {quoted}")
    return still


def verify_runtime_dependencies(project_root: Path) -> list[str]:
    """Prove the aiteam package and every declared dependency import, repairing what does not; returns what is broken.

    The failure this guards against is silent. A PEP 668 interpreter refuses
    ``pip install -e .`` outright; the updaters of earlier releases tolerate that
    (they print a warning and go on), so the aiteam package can be missing, an old
    copy, or recorded at an old version, and a new dependency can be missing, while
    the install reports success. The symptom is not an error but an MCP server that
    never starts, or a tool that fails when called.

    The package comes first: reinstalling it also installs the dependencies. The
    updater of an earlier release calls this function from the installer it has just
    pulled, so this check reaches users updating from a release without it.
    """
    broken = [] if _ensure_package(project_root) else ["aiteam (this checkout)"]
    return broken + _verify_declared_dependencies(project_root)


def install_python_package(project_root: Path) -> bool:
    """pip install -e . (retried past PEP 668), then the import checks; True when everything imports."""
    # pip can rebind another checkout's editable install to this one. Preserve
    # evidence only when the old binding already selected the requested source.
    global _editable_before_pip
    import runpy

    source = project_root / "src"
    reader = source / "aiteam" / "runtime" / "import_roots.py"
    _editable_before_pip = runpy.run_path(str(reader))["before_pip"](source, _managed()) if reader.is_file() else None
    print("[...] Installing the aiteam package and its dependencies (pip install -e .)...")
    if pip_install(["-e", "."], project_root):
        print("[OK] pip install -e . done")
    else:
        print("[WARN] pip install -e . failed - checking what is missing...")
    broken = verify_runtime_dependencies(project_root)
    if broken:
        _fail(f"Python package verification failed ({', '.join(broken)}).")
    return not broken


def _import_package_module(project_root: Path, name: str):
    """Import a module of this checkout's aiteam package (the update has installed its dependencies by then)."""
    import importlib

    source = str(project_root / "src")
    if source not in sys.path:
        sys.path.insert(0, source)
    return importlib.import_module(name)


def migrate_data_dir(project_root: Path, *, apply: bool = True) -> dict | None:
    """Update step: move the data directory out of the legacy location (docs/config-dir-compat-design.md §4.1).

    Only an update the user starts does this, before the install surface. The
    seven gates of aiteam.data_dir_migration decide; a gate that does not pass
    leaves the data where it is (it keeps working there) and the update goes on.
    Returns the outcome to record in installs.json, whose reason the
    data_dir_legacy notice shows; None when the data is not in the legacy place.
    """
    resolution = _hook_core().resolve_data_dir()
    if resolution.mode != "legacy":
        print(f"[OK] Data directory: {resolution.path} ({resolution.mode}), nothing to migrate")
        return None
    if FAILED:
        print("[SKIP] Incomplete installation. The data directory stays where it is.")
        return {"action": "apply" if apply else "dry_run", "ok": False, "reason": "not_run"}
    try:
        migration = _import_package_module(project_root, "aiteam.data_dir_migration")
        stop_if_idle = functools.partial(migration.stop_api_default, during_update=True)
        result = migration.migrate(apply=apply, stop_api=stop_if_idle)
    except Exception as exc:  # noqa: BLE001 - the update goes on with the data in place
        print(f"[WARN] Data directory migration did not run ({type(exc).__name__}: {exc});"
              f" the data stays at {resolution.path}")
        return {"action": "apply" if apply else "dry_run", "ok": False, "reason": "not_run",
                "error": f"{type(exc).__name__}: {exc}"[:300]}
    print(migration.format_result(result))
    return result.outcome()


def _finish_service_update(project_root: Path, folders: tuple[Path, ...]) -> None:
    """Use the just-updated package even if the updater imported the old one."""
    if FAILED:
        print("[SKIP] Some installation steps failed. The local service was left alone.")
        return
    source = project_root / "src"
    if not (source / "aiteam" / "runtime" / "installer.py").is_file():
        print("[WARN] Service check unavailable in this partial checkout. Run aiteam service status.")
        return
    print("[..] Checking the local AI Team OS service...", flush=True)
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-P", "-m", "aiteam.runtime.installer", str(project_root),
             json.dumps(_editable_before_pip), *map(str, folders)],
            env={**os.environ, "PYTHONPATH": str(source), "PYTHONIOENCODING": "utf-8"}, timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _fail(f"Could not finish the service check ({exc}). Run aiteam service status.")
        return
    if result.returncode:
        _fail("Could not verify the service update. Run aiteam service status.")


def record_install(project_root: Path, *, migration: dict | None = None) -> None:
    """Add this run to the data directory's install registry (installs.json; queries only)."""
    core = _hook_core()
    resolution = core.resolve_data_dir()
    record = {"host": "cc", "kind": "source", "config_dir": str(core.cc_config_dir()),
              "version": source_version(project_root), "baseline": str(project_root),
              "data_dir": str(resolution.path), "data_dir_mode": resolution.mode, "cc_version": _cc_version()}
    if migration is not None:
        record["migration"] = migration
        if migration.get("ok") and migration.get("migrated_at"):
            record["data_migrated_at"] = migration["migrated_at"]
    try:
        print(f"[OK] Install recorded in {_hook_versions().append_install_record(core.os_data_dir(), record)}")
    except OSError as exc:
        print(f"[WARN] Install not recorded: {exc}")
    # The last registration is also the final callback made by older updaters.
    # Fresh installs and --rollback never enter switch_hook_chains.
    global _update_folders
    if _update_folders and core.cc_config_dir() == _update_folders[-1]:
        folders, _update_folders = _update_folders, ()
        _finish_service_update(project_root, folders)


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="AI Team OS installer / updater",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python install.py            # fresh install\n"
            "  python install.py --update   # update existing installation\n"
            "  python install.py --config-dir ~/.other-claude  # install into another config folder\n"
            "  python install.py --force-mcp  # register global MCP even with the plugin enabled\n"
            "  python install.py --package    # only the aiteam package and its dependencies\n"
        ),
    )
    parser.add_argument(
        "--config-dir",
        metavar="PATH",
        help="Claude Code config folder to install into (default: CLAUDE_CONFIG_DIR, else the default folder)",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Run in update mode (delegates to scripts/update.py)",
    )
    parser.add_argument(
        "--force-mcp",
        action="store_true",
        help=(
            "Register the global MCP server even when the CC plugin is enabled "
            "(the plugin already provides the same server, so this loads it twice)"
        ),
    )
    parser.add_argument(
        "--no-migrate-data",
        action="store_true",
        help="With --update: leave the OS data directory where it is (no migration this time)",
    )
    parser.add_argument(
        "--package",
        action="store_true",
        help=("Only install this checkout's aiteam package and its dependencies, then prove they import "
              "(a PEP 668 refusal is retried); touches no Claude Code config. The Codex adapter's upgrade uses it"),
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="With --update: do not pull code or install packages; refresh from this checkout as it is",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help=("Point the config folder's hook chain back at its previous version and stop there (skills, "
              "commands, templates and the package stay); a full rollback is the old checkout's --update --offline"),
    )
    args = parser.parse_args()
    if (args.no_migrate_data or args.offline) and not args.update:
        parser.error("--no-migrate-data and --offline go with --update")
    if args.package:
        if args.update or args.config_dir or args.force_mcp:
            parser.error("--package goes alone")
        sys.exit(0 if install_python_package(Path(__file__).resolve().parent) else 1)
    if args.rollback and (args.update or args.package or args.force_mcp):
        parser.error("--rollback goes alone (with --config-dir at most)")
    apply_config_dir(args.config_dir)
    if not require_source_config():
        sys.exit(1)
    if args.rollback:
        sys.exit(0 if rollback_hooks() else 1)

    if args.update:
        # Delegate to the dedicated update script
        update_script = Path(__file__).resolve().parent / "scripts" / "update.py"
        if not update_script.exists():
            print("[FAIL] scripts/update.py not found - cannot run update")
            sys.exit(1)
        import importlib.util
        spec = importlib.util.spec_from_file_location("update_module", update_script)
        if spec is None or spec.loader is None:
            print("[FAIL] Could not load scripts/update.py")
            sys.exit(1)
        update_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(update_mod)  # type: ignore[union-attr]
        update_mod.run_update(Path(__file__).resolve().parent, config_dir=args.config_dir,
                              migrate_data=not args.no_migrate_data, offline=args.offline)
        return

    print("=" * 50)
    print("  AI Team OS Installer")
    print("=" * 50)
    print()

    project_root = Path(__file__).resolve().parent
    print_install_target()

    # 1. Python version (the gate at the top of this file already refused anything older than 3.11)
    print(f"[OK] Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")

    # 2. Check Node.js (optional, for Dashboard)
    has_node = check_command("node")
    has_npm = check_command("npm")
    if has_node and has_npm:
        result = subprocess.run(["node", "--version"], capture_output=True, text=True)
        print(f"[OK] Node.js {result.stdout.strip()}")
    else:
        print("[WARN] Node.js/npm not found - Dashboard build will be skipped")
        print("       Dashboard is optional; core functionality is unaffected")

    print()

    # 3. The aiteam package and its dependencies, proven by importing them the way
    # the MCP server will (a PEP 668 refusal is retried; see pip_install)
    install_python_package(project_root)
    print()

    # 4. Build Dashboard (optional)
    dashboard_dir = project_root / "dashboard"
    if dashboard_dir.exists() and has_node and has_npm:
        print("[...] Installing Dashboard dependencies...")
        run(["npm", "install"], cwd=str(dashboard_dir))
        print("[OK] Dashboard dependencies installed")

        print("[...] Building Dashboard...")
        run(["npm", "run", "build"], cwd=str(dashboard_dir))
        print("[OK] Dashboard built")
        print()
    elif dashboard_dir.exists():
        print("[SKIP] Dashboard build skipped (Node.js required)")
        print()

    # 5. Resolve (and only on an empty machine create) the data directory, and
    # record the install path for the update checker
    data_dir = prepare_data_dir()
    if data_dir is None:
        sys.exit(1)

    # Save project root path so session_bootstrap.py can locate the repo for update checks
    install_path_file = data_dir / "install_path.txt"
    install_path_file.write_text(str(project_root), encoding="utf-8")
    print(f"[OK] Install path recorded: {project_root}")

    # 6. Register the MCP server in the config folder's global config file, so the
    # ai-team-os tools are available in ALL projects, not just this directory.
    # Falls back to writing a project-level .mcp.json if global registration fails.
    config = _config_dir()
    print("[...] Registering MCP server globally...")
    register_global_mcp(project_root, force=args.force_mcp)

    # 7. Register hooks into the config folder's settings.json (and record the chain owner)
    print(f"[...] Registering hooks into {config / 'settings.json'}...")
    register_hooks(project_root)

    # 8. Agent templates, skills, commands and the /loop maintenance prompt
    print(f"[...] Copying agent templates, skills, commands and loop.md to {config}...")
    copy_agent_templates(project_root)
    copy_skills(project_root)
    copy_commands(project_root)
    install_loop_md(project_root)

    # 9. Record the install, then verify it
    record_install(project_root)
    if not verify_installation(project_root) or FAILED:
        print()
        print("[FAIL] Installation incomplete: fix the [FAIL] items above, then run python3 install.py again.")
        sys.exit(1)

    # 10. Done
    print()
    print("=" * 50)
    print("  Installation complete!")
    print("=" * 50)
    print()
    print("Next steps:")
    print()
    print("  Step 1 - Restart Claude Code")
    print("    Hooks and MCP tools activate on next launch.")
    print("    The MCP server starts the local API automatically when it connects.")
    print("    Verify: run /mcp in Claude Code and check ai-team-os tools are mounted.")
    print()
    print("  Step 2 - Verify the API is running:")
    print(f"    curl {_hook_core()._get_api_url()}/api/health")
    print("    Expected: {\"status\": \"ok\"}")
    print()
    if dashboard_dir.exists() and has_node:
        print("  Optional - Start the Dashboard:")
        print("    cd dashboard && npm run dev")
        print("    Visit: http://localhost:5174")
        print()
    print("  Step 3 - Create your first team in Claude Code:")
    print('    Tell it: "Create a web dev team with frontend, backend, and QA"')
    print()
    print("  Step 4 - First words to your session (do not skip):")
    print('    Tell it: "This project runs on AI Team OS - learn its tools and rules')
    print('    (start with /os-help), and use its task wall, memos and memory for')
    print('    everything you do." One sentence makes the OS the working protocol.')
    print()
    print("For more information: plugin/README.md")


if __name__ == "__main__":
    main()
