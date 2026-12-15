#!/usr/bin/env python3
"""AI Team OS uninstaller.

Removes the install surface of one Claude Code config folder (CLAUDE_CONFIG_DIR,
else the default folder; ``--config-dir`` picks another): the API process,
hooks, hook registrations, MCP registration, agent templates, skills, commands,
loop.md, and the ai-team-os pip package. Files go only when they hold bytes the
OS shipped (by the ledgers and the hook version manifests); what the user changed
or added, and anything at or under the user's own link, stays and is named. Hook
registrations go by the installer's own test (install.py ``_is_our_hook``), before the
hook files: a registration file that cannot be read, or is the user's link, is not
written, keeps the hook files in place and ends the run with exit code 1. The OS data
directory (aiteam.db, wherever the resolver finds it: ``aiteam paths`` shows it) and
the unread hook audit under ~/.local/state/ai-team-os (or $XDG_STATE_HOME) are kept
unless --purge-data is given; then the path, size and user_version of what would be
deleted are printed first and the deletion has to be confirmed.

Usage:
    python scripts/uninstall.py               # uninstall, keep the data directories
    python scripts/uninstall.py --dry-run     # show what would be removed
    python scripts/uninstall.py --purge-data  # also delete aiteam.db, reports, logs and the audit (asks first)
"""
import argparse
import functools
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    # Load the shared ownership checks from this checkout before removing the package.
    sys.path.insert(0, str(ROOT / "src"))

# The distribution name in pyproject.toml; the import package is aiteam.
DIST_NAME = "ai-team-os"

# What could not be done as needed (a registration file that cannot be read, or is the
# user's link); the run goes on with the rest and ends with exit code 1, naming them.
INCOMPLETE: list[str] = []


@functools.cache
def _installer():
    """install.py of this checkout: the same path section (hook_core) and --config-dir handling."""
    spec = importlib.util.spec_from_file_location("_aiteam_uninstall_installer", ROOT / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _core():
    return _installer()._hook_core()


def _config_dir() -> Path:
    return _core().cc_config_dir()


def _local_api_url() -> str | None:
    """The configured loopback address, an empty string to discover it, or None for a remote API."""
    url = os.environ.get("AITEAM_API_URL", "")
    if url:
        try:
            if urlsplit(url).hostname not in ("localhost", "127.0.0.1", "::1"):
                return None
        except ValueError:
            return None
    return url


def kill_api_process(dry_run: bool) -> str | None:
    """Stop a verified local service only when this installation supplies it."""
    print("[STEP 1] Stop API server")
    if os.environ.get("AITEAM_API_URL"):
        if _local_api_url() is None:
            print("[SKIP]   AITEAM_API_URL points to another host; no local API to stop")
        else:
            print("[SKIP]   AITEAM_API_URL specifies a connection address; the service stays running")
        return None
    try:
        from aiteam import runtime
        from aiteam.paths import DataDirMissing
        from aiteam.runtime import provider, registry
    except ImportError as exc:
        print(f"[WARN]   Cannot load the API ownership checks ({exc}); left running")
        return str(exc)
    try:
        db = registry.selected_db()
        status = runtime.inspect(db_path=db)
    except DataDirMissing:
        print("[SKIP]   No local database found")
        return None
    except (ImportError, OSError, registry.RuntimeConflict) as exc:
        print(f"[WARN]   Cannot verify the local API ({exc}); left running")
        return str(exc)

    if not status.ok:
        print(f"[SKIP]   {status.message}; left running")
        return status.message or status.reason
    if status.state in {"stopped", "paused"}:
        print(f"[SKIP]   No process listening on port {status.port}")
        return None
    try:
        same_install = provider.same(status.provider, provider.current())
    except (OSError, RuntimeError):
        same_install = False
    if (status.state != "running" or status.pid is None or status.created_at is None
            or status.db_path != str(db) or status.manager in {"center", "resident", "external"}
            or not same_install):
        print(f"[KEEP]   API on port {status.port} belongs to another installation or its ownership is unverified")
        return None
    print(f"[STOP]   AI Team OS API PID {status.pid} on port {status.port}")
    if dry_run:
        return None
    try:
        stopped = runtime.apply(
            "stop", url=status.url, db_path=db, force=True, pause_on_stop=False,
            expected_pid=status.pid, expected_created_at=status.created_at,
        )
    except ImportError as exc:
        print(f"[WARN]   Cannot load the API stop checks ({exc}); left running")
        return str(exc)
    if not stopped.ok or not stopped.detail.get("stopped"):
        problem = stopped.message or stopped.reason
        print(f"[WARN]   API stop could not be confirmed ({problem})")
        return problem
    print("[OK]     API stopped")
    return None


def purge_blocker(data_dir: Path) -> str | None:
    """Check the database and its known local addresses before deleting the directory."""
    try:
        from aiteam.api_port import read_api_port
        from aiteam.data_dir_migration import PORT_FILE_NAME, db_paths, find_db_holders
        from aiteam.paths import DB_NAME, DEFAULT_API_PORT
        from aiteam.runtime import listeners, registry
        from aiteam.storage.local_service import service_running
    except ImportError as exc:
        return f"the local service cannot be checked ({exc})"
    try:
        db = registry.selected_db(data_dir / DB_NAME)
        if db != (data_dir / DB_NAME).resolve():
            return f"the database has another registered path ({db})"
        registry.check_migration(db)
        if service_running(db):
            return f"the service still holds the database {db}"
        record = registry.load(db)
        saved_port = read_api_port(data_dir / PORT_FILE_NAME)
        ports = {saved_port or (record.port if record else None) or DEFAULT_API_PORT}
        if record and record.port:
            ports.add(record.port)
        if url := _local_api_url():
            ports.add(registry.local_address(url)[1])
        for port in sorted(ports):
            try:
                pids = listeners.listener_pids(port)
            except listeners.UnverifiedListenersError as exc:
                return f"not every process listening on port {port} can be seen ({_unverified(exc)})"
            if pids:
                return f"PID {_pid_list(pids)} still listening on port {port}"
        if os.name != "nt":
            probe = find_db_holders(db_paths(data_dir), timeout=5)
            if not probe.ok:
                return f"the open database files cannot be checked ({probe.error or probe.method})"
            if probe.holders:
                return f"PID {_pid_list(holder['pid'] for holder in probe.holders)} still using {db}"
    except (OSError, registry.RuntimeConflict) as exc:
        return f"the local service cannot be checked ({exc})"
    return None


def _pid_list(pids) -> str:
    return ", ".join(str(pid) for pid in sorted(pids))


def _unverified(exc) -> str:
    """An unverified lookup's reason, with the listeners it did see."""
    return f"{exc.reason}; PID {_pid_list(exc.pids)} seen listening" if exc.pids else exc.reason


def _abort_purge(purge: Path, reason: str) -> None:
    """Leave the data directory and stop the uninstall with exit code 1."""
    print(f"[ABORT]  {purge} is not deleted: {reason}.")
    print("         Stop the API (or close the sessions using it) and run the uninstaller again.")
    sys.exit(1)


def _incomplete(problem: str) -> None:
    print(f"[FAIL]   {problem}")
    INCOMPLETE.append(problem)


def _update_registration(root: Path, path: Path, change, dry_run: bool, *, by_hand: str, **options):
    """Merge ``change`` into one JSON registration file by design §3.8 (``hook_versions.update_json``).

    Read through a link; nothing to change, nothing written; otherwise one atomic
    replace. A file that cannot be read is never rewritten, one at the user's link is
    not written: either is named and makes the uninstall incomplete, and for a link
    ``by_hand`` and the ``manual`` text say what to delete in the file it points to.
    A dry run writes nothing and answers what the real run would do.
    """
    outcome = _installer()._hook_versions().update_json(root, path, change, create=False, preview=dry_run,
                                                        **options)
    if outcome.state in ("linked", "unknown"):
        _incomplete(outcome.reason)
        if outcome.manual:
            print(f"         {by_hand}:\n{outcome.manual}")
    return outcome


def remove_hooks_from_settings(dry_run: bool) -> bool:
    """Withdraw our hook entries from the config folder's settings.json; True when none is left registered there.

    The write follows design §3.8 (``_update_registration``), with a backup first. Ours
    are what the installer takes for its own (install.py ``_is_our_hook``): every spelling
    an OS installer wrote, by script name; another tool's hook stays.
    """
    print("\n[STEP 2] Clean settings.json")
    installer = _installer()
    versions = installer._hook_versions()
    config = _config_dir()
    dropped: list[dict] = []

    def change(settings: dict) -> dict:
        rest, _added, gone = versions.merge_registration(settings, [], installer._is_our_hook)
        dropped[:] = gone
        return rest

    outcome = _update_registration(
        config, config / "settings.json", change, dry_run, key="hooks", backup=versions.backup_suffix(),
        manual=lambda _old, _new: json.dumps(dropped, indent=2, ensure_ascii=False),
        by_hand="Delete these hook entries by hand in the file it points to, then run the uninstaller again")
    if outcome.state == "unchanged":
        print(f"[SKIP]   {outcome.path}: no AI Team OS hook registered")
    elif outcome.state == "written":
        backup = f" (backup {outcome.backup.name})" if outcome.backup else ""
        print(f"[REMOVE] {len(dropped)} hook(s) from {outcome.path}{backup}")
    return outcome.state in ("unchanged", "written")


def remove_hooks_dir(dry_run: bool, withdrawn: bool) -> None:
    """Remove the config folder's hook chain (hooks/ai-team-os/) once nothing runs it (design §3.5, W6).

    ``hook_versions.remove`` waits until running sessions have picked up the withdrawal;
    then, while settings.json still runs a file of the chain (or cannot be read),
    nothing is removed; otherwise it removes every version folder by its manifest, the
    entry stubs by the stub ledger, CURRENT and the owner record, and the files a flat
    chain held by name (the installer's hook lists). Anything else stays and is named,
    and so do the folders it is in. ``withdrawn`` is what the dry run previews.
    """
    print("\n[STEP 3] Remove hook scripts")
    chain = _core().cc_main_chain_dir()
    if dry_run and not withdrawn:
        print(f"[KEEP]   {chain}: left in place, since settings.json may still register it (see above); "
              "run the uninstaller again once that is sorted out")
        return
    installer = _installer()
    versions = installer._hook_versions()
    config = _config_dir()
    known = (*installer.HOOK_SCRIPTS, *installer.HOOK_SUPPORT_MODULES, *installer.RETIRED_HOOK_SCRIPTS,
             *installer.PLUGIN_CHAIN_FILES)
    if dry_run:
        removal = versions.removal(config, chain, known=known)
    else:
        print(f"[..]     Waiting up to {versions.settle_seconds():g} s for running sessions to drop the hooks ...")
        removal = versions.remove(config, chain, registration_file=config / "settings.json", known=known)
    if not (removal.files or removal.folders or removal.kept):
        print(f"[SKIP]   {chain} (not found)")
        return
    for line in removal.kept:
        print(f"[KEEP]   {line}")
    INCOMPLETE.extend(str(note) for note in removal.kept if note.state == "in_use")  # still registered: not done
    if removal.files or removal.versions:
        print(f"[REMOVE] {chain}: {len(removal.files)} file(s), version folders: "
              f"{', '.join(removal.versions) or 'none'}")


def remove_mcp_from_claude_json(dry_run: bool) -> None:
    """Remove our server from ``mcpServers`` of the config folder's global config file (design §3.8)."""
    print("\n[STEP 4] Remove MCP registration")
    global_config = _core().cc_global_config()
    ours = _installer().MCP_SERVER_NAME

    def change(document: dict) -> dict:
        servers = document.get("mcpServers")
        if isinstance(servers, dict) and ours in servers:
            document["mcpServers"] = {name: entry for name, entry in servers.items() if name != ours}
        return document

    outcome = _update_registration(
        global_config.parent, global_config, change, dry_run, key="mcpServers",
        manual=lambda _old, _new: f'mcpServers -> "{ours}"',
        by_hand="Delete this entry by hand in the file it points to")
    if outcome.state == "unchanged":
        print(f"[SKIP]   '{ours}' not registered in {outcome.path}")
    elif outcome.state == "written":
        print(f"[REMOVE] '{ours}' from {outcome.path} mcpServers")


def _remove_copies(config: Path, copies: list, label: str, dry_run: bool) -> None:
    """The uninstall column of design §10.4 B: delete the copies a ledger proves the OS's, name the ones left.

    A folder a removed file leaves empty below its kind's folder (a skill's) goes with it.
    """
    ledgers = _installer()._template_ledger()
    removed = [copy for copy in copies if copy.removable]
    for copy in () if dry_run else removed:
        ledgers.managed_paths.unlink(config, copy.installed)
        for parent in copy.installed.relative_to(config).parents[:-2]:
            ledgers.managed_paths.remove_empty_dir(config, config / parent)
    for tag, text in ledgers.kept_lines(copies, label):
        print(f"[{tag}]   {text}")
    print(f"[REMOVE] {len(removed)} {label}")


def remove_agent_templates(dry_run: bool) -> None:
    """Delete our agent templates from the config folder's agents/: only bytes the OS shipped.

    The template ledger (plugin/config/agent-template-ledger.json) says what the OS
    ever shipped under each name, retired templates included. A file under one of
    those names with other bytes was edited by the user, or is their own file with
    that name: it is kept and named. Without a readable ledger nothing is removed.
    """
    print("\n[STEP 5] Remove agent templates")
    config = _config_dir()
    ledgers = _installer()._template_ledger()
    tree = ledgers.shipped_tree(ROOT / "plugin")  # the templates this uninstaller's own tree ships
    try:
        ledger = ledgers.load(tree.ledger)
    except ledgers.LedgerError as exc:
        print(f"[SKIP]   {config / 'agents'}/: {exc}; no template removed")
        return
    _remove_copies(config, ledgers.classify(config / "agents", tree.agents, ledger, root=config),
                   "agent template(s)", dry_run)


def _users_in_skill_folders(config: Path, copies: list) -> list[Path]:
    """What else the OS skill folders of ``copies`` hold: the user's files, links and folders, outermost only.

    The ledger lists only names the OS shipped; whatever else is in such a folder keeps
    the folder from going and is named. A folder that is the user's link is named with
    the copies (``kept_lines``) and not looked into.
    """
    managed = _installer()._template_ledger().managed_paths
    listed = {copy.installed for copy in copies}
    found: list[Path] = []
    pending = sorted({config / "skills" / copy.name.split("/")[1] for copy in copies
                      if copy.name.startswith("skills/")})
    while pending:
        folder = pending.pop()
        if managed.inspect(config, folder).kind != "other" or not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if path in listed:
                continue
            if any(shipped.is_relative_to(path) for shipped in listed):
                pending.append(path)  # an OS folder with something of the user's in it
            else:
                found.append(path)
    return sorted(found)


def _remove_assets(prefix: str, label: str, dry_run: bool) -> None:
    """Delete the config folder's skills, commands or loop.md (``prefix``) that hold bytes the OS shipped.

    Design D6 and §3.7 of docs/atomic-install-design.md, by the asset ledger
    (plugin/config/asset-ledger.json): the current, an older and a retired version go,
    file by file; anything else under a name the ledger lists (edited, a link, a folder,
    unreadable) stays and is named, and so does whatever else the user put into an OS
    skill folder, which then stays too. Files under names the ledger never listed are
    not the OS's and are not touched. Without a readable ledger nothing is removed.
    """
    ledgers = _installer()._template_ledger()
    config = _config_dir()
    try:
        ledger = ledgers.load(ROOT / "plugin" / ledgers.ASSET_LEDGER_IN_PLUGIN)
    except ledgers.LedgerError as exc:
        print(f"[SKIP]   {config / prefix}: {exc}; no {label} removed")
        return
    copies = [copy for copy in ledgers.classify_assets(config, ROOT / "plugin", ledger)
              if copy.name.startswith(prefix)]
    for path in _users_in_skill_folders(config, copies):
        print(f"[KEEP]   {path}: not the OS's, left as it is (and so is the skill folder it is in)")
    _remove_copies(config, copies, label, dry_run)


def remove_skills(dry_run: bool) -> None:
    """Delete the OS's skill files from the config folder's skills/, then the skill folders left empty."""
    print("\n[STEP 5b] Remove skills")
    _remove_assets("skills/", "skill file(s)", dry_run)


def remove_commands(dry_run: bool) -> None:
    """Delete the OS's slash commands (retired ones included) from the config folder's commands/."""
    print("\n[STEP 5c] Remove commands")
    _remove_assets("commands/", "command(s)", dry_run)


def remove_loop_md(dry_run: bool) -> None:
    """Delete the config folder's loop.md when it holds a version of the OS's /loop prompt."""
    print("\n[STEP 5d] Remove /loop maintenance prompt")
    _remove_assets("loop.md", "/loop prompt(s)", dry_run)


def _tree_size(root: Path) -> int:
    """Bytes of every file under *root* (links not followed)."""
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def choose_purge_target(dry_run: bool) -> Path | None:
    """--purge-data: show what would be deleted, then ask; the directory to delete, or None to keep it.

    The data directory is the one the resolver finds (docs/config-dir-compat-design.md
    §10 item 5), not a fixed path. Its path, size and the database's user_version
    are printed before anything is asked: a deleted database cannot be rebuilt.
    Two databases (conflict) or none found: nothing is deleted.
    """
    core = _core()
    resolution = core.resolve_data_dir()
    print("\n[PURGE]  --purge-data deletes the OS data directory: every project, task, memory and report")
    if resolution.mode == "missing":
        print("[SKIP]   No OS data directory found; nothing to delete")
        return None
    if resolution.mode == "conflict":
        for candidate in resolution.evidence:
            if candidate.state == "database":
                print(f"[KEEP]   {candidate.path}: {candidate.db_size} bytes, user_version {candidate.user_version}")
        print("[KEEP]   Two databases were found; keep one first (aiteam paths compares them). Nothing deleted")
        return None
    path = resolution.path
    facts = core.inspect_data_dir("purge", path)
    real = os.path.realpath(path)
    shown = f"{path} -> {real}" if real != os.path.abspath(path) else str(path)
    if facts.state != "database":
        # The directory comes from the resolver, so from AITEAM_DATA_DIR when that is
        # set: without an OS database in it, it may be any folder of the user's.
        print(f"[KEEP]   {shown} ({resolution.mode}) is not an OS data directory: no readable aiteam.db "
              f"({facts.state}). Nothing deleted")
        return None
    print(f"[PURGE]  {shown} ({resolution.mode})")
    print(f"         {_tree_size(Path(real))} bytes in all; aiteam.db user_version {facts.user_version}")
    if dry_run:
        print("[DRY RUN] would ask for confirmation before deleting it")
        return path
    try:
        answer = input('Type "delete" to delete it for good; anything else keeps it: ')
    except EOFError:
        answer = ""
    if answer.strip().lower() != "delete":
        print("[KEEP]   Not confirmed; the data directory and the unread hook audit are kept")
        return None
    return path


def _purge(path: Path, dry_run: bool) -> None:
    """Delete the data directory (the one a link names, and the link) and what a migration left pointing at it."""
    real = Path(os.path.realpath(path))
    print(f"[REMOVE] {real} (--purge-data: aiteam.db, reports and logs)")
    from aiteam.data_dir_migration import marker_kind

    legacy = Path(os.path.expanduser(_core().LEGACY_DATA_DIR))
    leftover, _problem = marker_kind(legacy, real)
    if leftover:
        print(f"[REMOVE] {legacy} ({leftover} left by the data directory migration)")
    for left in sorted(legacy.parent.glob(legacy.name + ".migrated-*")) if legacy.parent.is_dir() else []:
        print(f"[KEEP]   {left} (an older copy a migration kept; delete it by hand when no longer needed)")
    if dry_run:
        return
    shutil.rmtree(real, ignore_errors=True)
    if path.is_symlink():
        path.unlink()
    if leftover == "symlink":
        legacy.unlink()
    elif leftover == "stub":
        shutil.rmtree(legacy, ignore_errors=True)


def remove_data_dirs(dry_run: bool, purge: Path | None) -> None:
    """Remove runtime state; the data directory itself only when a purge was confirmed (*purge*)."""
    print("\n[STEP 6] Remove data directories")
    try:
        data_dir = _core().os_data_dir()
    except OSError:
        data_dir = None  # nothing found: nothing of ours to remove there

    # The unread hooks' invocation audit (hook_core.InvocationAudit), one
    # subdirectory per host; it follows XDG_STATE_HOME like the hooks do.
    audit_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "ai-team-os"

    if purge is not None:
        _purge(purge, dry_run)
        if audit_dir.exists():
            print(f"[REMOVE] {audit_dir} (--purge-data: unread hook invocation audit)")
            if not dry_run:
                shutil.rmtree(audit_dir, ignore_errors=True)
        return
    if data_dir is not None:
        # Supervisor state and the install path marker go with the install; the data stays.
        for name in ("supervisor-state.json", "install_path.txt"):
            stale = data_dir / name
            if stale.exists():
                print(f"[REMOVE] {stale}")
                if not dry_run:
                    stale.unlink(missing_ok=True)
        print(f"[KEEP]   {data_dir} (aiteam.db and logs; --purge-data deletes it)")
    if audit_dir.exists():
        print(f"[KEEP]   {audit_dir} (unread hook invocation audit; --purge-data deletes it)")

    # Plugin data (venv)
    plugins_data = _config_dir() / "plugins" / "data"
    if plugins_data.exists():
        for d in plugins_data.iterdir():
            if "ai-team-os" in d.name:
                print(f"[REMOVE] {d}")
                if not dry_run:
                    shutil.rmtree(d, ignore_errors=True)


def _installed_version() -> str | None:
    """The ai-team-os version this interpreter has, read by a fresh process."""
    probe = subprocess.run(
        [sys.executable, "-c", "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))", DIST_NAME],
        capture_output=True, text=True,
    )
    return probe.stdout.strip() if probe.returncode == 0 else None


def pip_uninstall(dry_run: bool) -> None:
    """Uninstall the ai-team-os distribution and check that it is gone."""
    print("\n[STEP 7] Uninstall pip package")
    version = _installed_version()
    if version is None:
        print(f"[SKIP]   {DIST_NAME} is not installed for {sys.executable}")
        return
    print(f"[REMOVE] pip uninstall {DIST_NAME} ({version})")
    if dry_run:
        return
    result = subprocess.run(
        [sys.executable, "-m", "pip", "uninstall", DIST_NAME, "-y"],
        capture_output=True, text=True,
    )
    left = _installed_version()
    if left is None:
        print(f"[OK]     {DIST_NAME} uninstalled")
    else:
        output = (result.stdout + result.stderr).strip()
        print(f"[WARN]   {DIST_NAME} {left} is still installed (pip exit {result.returncode}): {output}")


def main() -> None:
    installer = _installer()  # loading install.py switches the output to UTF-8
    parser = argparse.ArgumentParser(description="Uninstall AI Team OS")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    parser.add_argument(
        "--config-dir", metavar="PATH",
        help="Claude Code config folder to uninstall from (default: CLAUDE_CONFIG_DIR, else the default folder)",
    )
    data = parser.add_mutually_exclusive_group()
    data.add_argument(
        "--purge-data", action="store_true",
        help="Also delete the OS data directory (aiteam paths shows where): aiteam.db with every project, "
             "task, memory and report, and the records and logs kept beside it (notice records, "
             "compact-events.jsonl, installs.json, debug logs); and the unread hook audit under "
             "~/.local/state/ai-team-os. Refused when that directory holds no OS database. "
             "Its path, size and user_version are shown and the deletion must be confirmed. "
             "This cannot be undone; back the directory up first",
    )
    data.add_argument(
        "--keep-data", action="store_true",
        help="Keep the data directory. This is the default now; the flag is still accepted",
    )
    args = parser.parse_args()

    installer.apply_config_dir(args.config_dir)
    if not installer.require_source_config():
        sys.exit(1)
    print("=" * 50)
    print(f"  AI Team OS Uninstaller {'[DRY RUN]' if args.dry_run else ''}")
    print("=" * 50)
    _installer().print_install_target()
    # Asked before anything is removed, so a "no" leaves an uninstall that keeps the data.
    purge = choose_purge_target(args.dry_run) if args.purge_data else None

    unverified = kill_api_process(args.dry_run)
    if purge is not None and unverified:
        # Stop before anything is removed; the gate before the deletion below decides.
        _abort_purge(purge, f"the API on its port may still be running ({unverified})")
    # The registration goes first: no session is left running a command whose file is gone (W6).
    remove_hooks_dir(args.dry_run, withdrawn=remove_hooks_from_settings(args.dry_run))
    remove_mcp_from_claude_json(args.dry_run)
    remove_agent_templates(args.dry_run)
    remove_skills(args.dry_run)
    remove_commands(args.dry_run)
    remove_loop_md(args.dry_run)
    if purge is not None:
        blocker = purge_blocker(purge)
        if blocker and args.dry_run:
            print(f"[CHECK]  Now {blocker}; the real run deletes {purge} only once the port is free")
        elif blocker:
            _abort_purge(purge, blocker)
    remove_data_dirs(args.dry_run, purge)
    pip_uninstall(args.dry_run)

    print()
    print("=" * 50)
    if args.dry_run:
        print("  Dry run complete - no changes made.")
    elif INCOMPLETE:
        print("  Uninstall incomplete: sort out what is named below, then run it again.")
    else:
        print("  Uninstall complete.")
        print("  *** Restart Claude Code to stop active hooks ***")
    for problem in INCOMPLETE:
        print(f"  - {problem}")
    print("=" * 50)
    if INCOMPLETE:
        sys.exit(1)


if __name__ == "__main__":
    main()
