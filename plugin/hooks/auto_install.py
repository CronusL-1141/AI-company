#!/usr/bin/env python3
"""Auto-install aiteam package on first launch.

This hook runs FIRST in SessionStart, before any other hook that depends
on the aiteam package. It uses only stdlib — no third-party imports.

On first marketplace install, aiteam is not pip-installed. This script
detects that and installs it automatically. User needs to restart CC once
after installation for MCP server to pick up the package.

What the user sees goes through user_notice (one line each, local render):
installed (E03), upgraded (E04), failed with a reason (E05), outdated global
hook copies re-synced (E12). While pip runs, install-state.json says so, and
session_bootstrap shows "installing" instead of "service not running" (E02).
A failed install is not retried on every session: only when the interpreter
or the plugin version changed, or 24 hours after the failure. A package that is not
this self-heal's (an editable install of a source tree, or the package of a config
folder a source install owns) is never upgraded: one stderr line says what to run.
"""
import functools
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

# Retired 2026-07-27 (batch 5): _ensure_agent_teams_env() silently wrote
# CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1 into the user's *global* settings.json on
# every SessionStart. Two reasons it had to go: (1) CC's Agent Teams tool group is
# gone, so the flag no longer switches anything on; (2) a plugin editing the user's
# global config behind their back is out of bounds — the only user-global writes
# this project performs must come from an explicit install/update run.


def _self_heal_interpreter():
    """Rewrite plugin manifest interpreter tokens to sys.executable (idempotent).

    Static plugin manifests (hooks/hooks.json, .mcp.json) cannot embed
    per-machine absolute paths, so they ship with a generic `python3` token.
    Bare tokens re-create the two failure modes the project already paid for:
    macOS without a `python` shim (command-not-found) and project .venv
    hijacking resolution (e2d0fbb). This hook runs under a working interpreter
    — the same one that pip-installs aiteam — so we rewrite the token to its
    absolute path, restoring the sys.executable invariant for MCP + all hooks.
    Idempotent: rewritten commands no longer start with python/python3.
    Each manifest is judged and written through managed_paths with the plugin root as
    the managed root (design §3.6): one at or under a link, or unreadable, is skipped
    silently, the rest is replaced atomically. Never blocks SessionStart: every
    failure is swallowed.
    """
    root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    exe = sys.executable
    versions = _hook_versions()
    if not root or not exe or versions is None:
        return
    quoted_exe = f'"{exe}"' if " " in exe else exe

    def hooks_manifest(data: dict) -> dict:  # shell-form commands: replace the leading interpreter token
        for groups in data.get("hooks", {}).values():
            for group in groups:
                for hook in group.get("hooks", []):
                    cmd = hook.get("command", "")
                    for token in ("python3 ", "python "):
                        if cmd.startswith(token):
                            hook["command"] = quoted_exe + " " + cmd[len(token):]
                            break
        return data

    def mcp_manifest(data: dict) -> dict:  # exec form: the command field is the bare program
        server = data.get("mcpServers", {}).get("ai-team-os")
        if server and server.get("command") in ("python", "python3"):
            server["command"] = exe
        return data

    from pathlib import Path
    for relative, key, change in (("hooks/hooks.json", "hooks", hooks_manifest), (".mcp.json", "mcpServers", mcp_manifest)):
        try:
            versions.update_json(Path(root), Path(root) / relative, change, key=key, create=False)
        except Exception:
            pass  # Silent failure — non-critical


GITHUB_URL = "git+https://github.com/CronusL-1141/AI-company.git"
DIST_NAME = "ai-team-os"  # the distribution name in pyproject.toml; the import package is aiteam

RUNTIME_HOOKS_DIRNAME = "ai-team-os"

# Hooks retired from the manifest. The self-heal sync removes their runtime copies
# and settings.json entries, the same way install.py's update does; otherwise a
# plugin user keeps firing a retired hook on every event forever. Mirror of
# install.py RETIRED_HOOK_SCRIPTS (I8 pins the two lists together).
RETIRED_HOOK_SCRIPTS = (
    "task_completed_gate.py",
    "pipeline_gate.py",
    "autopilot_auto_stop.py",
    "cc_task_bridge.py",
    "meeting_ecosystem_writeback.py",
    "turn_end_guard.py",
)


def _version_tuple(v: str) -> tuple:
    """Parse a dotted version into a comparable int tuple ('1.10.2' → (1,10,2)).

    Stdlib-only (no `packaging`): stops at the first non-digit in each part, so
    pre-release suffixes degrade gracefully to their numeric prefix.
    """
    out = []
    for part in str(v).split("."):
        num = ""
        for ch in part:
            if ch.isdigit():
                num += ch
            else:
                break
        out.append(int(num) if num else 0)
    return tuple(out)


def _plugin_version():
    """Version declared by the bundled plugin (CLAUDE_PLUGIN_ROOT/.claude-plugin/plugin.json)."""
    root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    if not root:
        return None
    try:
        from pathlib import Path
        data = json.loads((Path(root) / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        return data.get("version")
    except Exception:
        return None


def _installed_version():
    """Version of the pip-installed aiteam package, or None if not importable."""
    try:
        import aiteam
        return getattr(aiteam, "__version__", None)
    except Exception:
        return None


def _editable_tree():
    """The source tree pip records the aiteam package as an editable install of (PEP 610 direct_url.json,
    written by ``pip install -e``: install.py, the Codex adapter, a developer); None when it is not one."""
    from importlib import metadata
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    try:
        record = json.loads(metadata.distribution(DIST_NAME).read_text("direct_url.json") or "{}")
    except Exception:
        return None
    info = record.get("dir_info") if isinstance(record, dict) else None
    if not isinstance(info, dict) or info.get("editable") is not True:
        return None
    url = str(record.get("url") or "")
    parts = urlsplit(url)
    return url2pathname(parts.path) if parts.scheme == "file" else url or "an unknown tree"


def _upgrade_held(notice, core) -> str:
    """Why the installed package is not this self-heal's to upgrade (an editable install of a source tree, or
    a config folder a source install owns: ``_chain_owner``), and what to run instead; "" when it is."""
    tree = _editable_tree()
    if tree is not None:
        return (f"it is an editable install of {tree}; update that tree there (python3 install.py --update, "
                "or python3 scripts/codex_adapter.py upgrade for the Codex adapter)")
    if _chain_owner(notice, core) == "source":
        return "a source install owns this config folder; run python3 install.py --update in its checkout"
    return ""


def _main_chain_registered(core) -> bool:
    """True if the config folder's settings.json runs any script of the main chain folder (one judge:
    hook_versions.registration, by the chain folder's name in the command) and its http hooks post to
    the service's present address (none at all, when this Claude Code has no http hooks)."""
    versions = _hook_versions()
    try:
        config = core.cc_config_dir()
        http = versions.http_hooks
        urls = http.registered_urls(json.loads((config / "settings.json").read_text(encoding="utf-8")))
        if urls != {core._get_api_url() + http.PATH} and (urls or not http.too_old(_cc_version(versions))):
            return False
        return bool(versions.registration(config, config / "settings.json", core.cc_main_chain_dir()).names)
    except Exception:
        return False


@functools.cache
def _cc_version(versions) -> str:
    """This Claude Code's version, asked at most once per run; "" when it cannot be told."""
    return versions.http_hooks.cc_version()


# pip gets this long; the SessionStart hook timeout in hooks.json is 300s, so a
# slow install still ends with a rendered line instead of a hard hook kill.
PIP_BUDGET_S = 280
# A failed install is retried after this long even when nothing else changed.
RETRY_AFTER_FAILURE_S = 24 * 3600

_NETWORK_MARKERS = (
    "could not resolve host", "failed to connect", "network is unreachable",
    "temporary failure in name resolution", "connection refused", "connection reset",
    "timed out", "unable to access", "max retries exceeded", "proxyerror",
    "name or service not known", "nodename nor servname",
)


def _user_notice():
    """Load the shared notice module next to this file; None if it cannot load."""
    module = sys.modules.get("user_notice")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_notice.py")
        spec = importlib.util.spec_from_file_location("user_notice", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["user_notice"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("user_notice", None)
        return None


def _hook_core(notice):
    """hook_core (the path section) through user_notice's loader; None without it."""
    return notice._core() if notice is not None else None


def _hook_versions():
    """The version store next to this file (hook_versions.py, with managed_paths); None if it cannot load."""
    module = sys.modules.get("hook_versions")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_versions.py")
        spec = importlib.util.spec_from_file_location("hook_versions", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["hook_versions"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("hook_versions", None)
        return None


def _prepare_data_dir(core) -> None:
    """Create the OS data directory on a machine that has none (docs/config-dir-compat-design.md §5.2).

    The plugin's first run is one of the few places allowed to create it, and
    only when nothing exists anywhere. A legacy directory is used where it is:
    moving data is for an update the user starts, never a session start, which
    has no right to stop a service other sessions may be using (§4.1, plugin
    path); the API's data_dir_legacy notice tells a plugin user how to move it
    when they want to. Data left elsewhere is not shadowed by an empty
    directory; session_bootstrap reports it. Never raises.
    """
    if core is None:
        return
    try:
        core.create_data_dir_if_absent()
    except Exception as exc:  # noqa: BLE001 - a session start must go on
        sys.stderr.write(f"[AI Team OS] data directory not prepared: {exc}\n")


def _failure_reason(error: str) -> str:
    """Classify a failed pip run: pep668, python_old, no_git, network or unknown."""
    text = (error or "").lower()
    if "externally-managed-environment" in text:
        return "pep668"
    if "requires a different python" in text or "requires-python" in text:
        return "python_old"
    if "cannot find command 'git'" in text or "no such file or directory: 'git'" in text:
        return "no_git"
    if any(marker in text for marker in _NETWORK_MARKERS):
        return "network"
    return "unknown"


def _preflight_failure():
    """A reason pip cannot succeed at all, found without running it; None when pip may run."""
    import shutil

    if sys.version_info < (3, 11):  # noqa: UP036 - the self-heal entry must explain an old Python
        return "python_old"
    if shutil.which("git") is None:
        return "no_git"
    return None


def _user_directory() -> str:
    """Where ``pip install --user`` puts packages, as the user would write it."""
    import site

    base, home = site.getuserbase(), os.path.expanduser("~")
    return "~" + base[len(home):] if base.startswith(home + os.sep) else base


def _runs_from_user_directory(fresh: bool) -> bool:
    """Would what ``pip install --user`` puts there be what runs? Not under a Python told to ignore that directory,
    nor when the copy to replace sits elsewhere: the local service keeps starting from the one it is registered with."""
    import site

    if not site.ENABLE_USER_SITE:
        return False
    if fresh:
        return True
    import aiteam

    return os.path.realpath(aiteam.__file__).startswith(os.path.realpath(site.getusersitepackages()) + os.sep)


def _python_version() -> str:
    return ".".join(str(part) for part in sys.version_info[:3])


def _write_install_state(notice, state: dict) -> None:
    """Replace install-state.json atomically. Never raises."""
    if notice is None:
        return
    try:
        path = notice.install_state_path()
    except OSError:
        return  # no data directory: nowhere to keep it, and it is never created here
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def _pid_alive(pid) -> bool:
    if sys.platform == "win32":  # os.kill(pid, 0) terminates the process on Windows
        return True
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _pip_install(upgrade: bool, user: bool = False):
    """Install/upgrade aiteam from GitHub (PyPI may lag). Returns (ok, error_or_None).

    The marketplace plugin dir is not pip-installable (no pyproject), so GitHub is
    the source for both fresh installs and version upgrades. ``user``: into the user's own
    directory, for a Python that takes no packages (PEP 668: Homebrew's, some Linux
    distributions'); nothing of that Python's own is touched. Never raises.
    """
    args = [sys.executable, "-m", "pip", "install"]
    if upgrade:
        args.append("--upgrade")
    args.append(GITHUB_URL)
    if user:
        args += ["--user", "--break-system-packages"]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=PIP_BUDGET_S)
        if proc.returncode == 0:
            return True, None
        return False, (proc.stderr or proc.stdout or "").strip()[-2000:]
    except Exception as e:  # noqa: BLE001 — must never block SessionStart
        return False, str(e)[:2000]


# Plugin files that never go into the main chain: the self-heal entry itself (it would
# re-register the chain from inside the chain) and the stub source (the stub is written
# under every entry name instead).
_NOT_IN_CHAIN = ("auto_install.py", "entry_stub.py")
# The removal entry the chain carries for when the plugin is gone (E06): run by name, so it gets a stub.
_MANUAL_ENTRIES = ("uninstall_main_chain.py",)
_EXTRACT = re.compile(r'/hooks/([\w-]+\.py)"?(?:\s+(\S+))?\s*$')


def _plugin_chain(core, versions):
    """(the plugin's hook release, the registration surface) read from CLAUDE_PLUGIN_ROOT; (None, []) without one.

    The plugin's own hooks.json is the source of truth for the hooks that run a process
    (minus auto_install: the self-heal entry must never be in the installed chain); the
    http hooks come from http_hooks, with this machine's service address, unless this
    Claude Code has none. Commands use install.py's exact format, so this and a source
    install converge on the same registration.
    """
    from pathlib import Path

    root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    if not root or core is None or versions is None:
        return None, []
    hooks = Path(root) / "hooks"
    try:
        manifest = json.loads((hooks / "hooks.json").read_text(encoding="utf-8"))
        names = sorted(path.name for path in hooks.glob("*.py") if path.name not in _NOT_IN_CHAIN)
    except (OSError, ValueError):
        return None, []
    py_exe = str(sys.executable).replace("\\", "/")
    command_dir = core.cc_main_chain_command_dir()  # ${CLAUDE_CONFIG_DIR:-...} on POSIX (install.py hook_command)

    def command(script: str, arg: str) -> str:
        line = f'"{py_exe}" "{command_dir}/{script}"'
        return f"{line} {arg}" if arg else line

    surface, entries = [], set(_MANUAL_ENTRIES)
    for event, groups in manifest.get("hooks", {}).items():
        for group in groups:
            rebuilt = []
            for hook in group.get("hooks", []):
                found = _EXTRACT.search(hook.get("command", ""))
                if not found or found.group(1) in _NOT_IN_CHAIN:
                    continue
                script, arg = found.group(1), found.group(2) or ""
                entries.add(script)
                rebuilt.append(versions.command_handler(command(script, arg), hook.get("timeout")))
            if rebuilt:
                surface.append((event, group.get("matcher", ""), rebuilt))
    try:
        release = versions.Release.from_folder(hooks, names, sorted(entries & set(names)), _plugin_version() or "")
    except OSError:
        return None, []
    http = versions.http_hooks
    if not http.too_old(_cc_version(versions)):
        surface += http.entries(core._get_api_url(), command)
    return release, surface


def _sync_main_chain(core, owner: str = ""):
    """Converge every entry point onto one runtime chain (the '单运行时' core); returns how many hooks it added.

    The plugin's hook files become one version folder of the config folder's main
    chain, CURRENT is switched to it, and the chain is registered in settings.json
    with the absolute sys.executable path (Windows-safe, and what lets the yield
    sentinel dedupe the plugin's own copies). Same registration rule as install.py
    (hook_versions.hook_script): every entry we own (a current or retired script, by name) is dropped
    and the current surface rebuilt; every hook we do not own stays where it was.
    ``owner`` is who owns the chain as judged before (the owner record on disk comes
    first; "source": the plugin writes nothing, W5). A settings.json that cannot be
    read, or is the user's link, is not written. Stdlib-only; never raises.
    """
    versions = _hook_versions()
    release, surface = _plugin_chain(core, versions)
    if release is None:
        return 0
    config, chain = core.cc_config_dir(), core.cc_main_chain_dir()
    owned = set(release.files) | set(RETIRED_HOOK_SCRIPTS)
    counts = {}

    def change(settings: dict) -> dict:
        merged, counts["added"], _dropped = versions.merge_registration(
            settings, surface, lambda command: versions.hook_script(command, RUNTIME_HOOKS_DIRNAME) in owned)
        return merged

    try:
        planned = versions.plan(config, chain, release, installed_by="plugin", owner=owner,
                                known=(*release.files, "auto_install.py"), retired=RETIRED_HOOK_SCRIPTS)
        if planned.refusal:
            return 0
        versions.apply(planned, owner={"installed_by": "plugin", "baseline": os.environ.get("CLAUDE_PLUGIN_ROOT", ""),
                                       "version": release.version})
        outcome = versions.update_json(config, config / "settings.json", change, key="hooks",
                                       backup=versions.backup_suffix())
        registered = outcome.state in ("written", "unchanged")
        _post_from_plugin(versions, [] if registered else surface)
        if registered:
            versions.prune(config, chain)
    except Exception:  # noqa: BLE001 - a session start must go on
        return 0
    return counts.get("added", 0) if outcome.state == "written" else 0


def _post_from_plugin(versions, surface) -> None:
    """Keep the http hooks of ``surface`` in the plugin's own hooks.json, and no others.

    Only while settings.json cannot carry them (it is the user's link): registered in
    both, each would run twice. Claude Code read this file before the session started, so
    what is added here is there from the next session on.
    """
    manifest_path = _plugin_manifest()
    http = [(event, matcher, handlers) for event, matcher, handlers in surface
            if all(map(versions.http_hooks.is_ours, handlers))]
    versions.update_json(manifest_path.parents[1], manifest_path, key="hooks", create=False,
                         change=lambda manifest: versions.merge_registration(manifest, http, lambda _command: False)[0])


def _plugin_manifest():
    from pathlib import Path

    return Path(os.environ.get("CLAUDE_PLUGIN_ROOT", ""), "hooks", "hooks.json")


def _posted_from_plugin() -> set:
    """The addresses the plugin's own hooks.json posts events to."""
    http = _hook_versions().http_hooks
    return http.registered_urls(http.read_settings(_plugin_manifest()))


def _main_chain_diff(core):
    """What keeps the main chain from being the plugin's version: [] when CURRENT names it and it is whole.

    One comparison of version names (design §3.10); the entries are the files of the
    release that the running version does not have byte for byte.
    """
    versions = _hook_versions()
    release, _surface = _plugin_chain(core, versions)
    if release is None:
        return []
    config, chain = core.cc_config_dir(), core.cc_main_chain_dir()
    status = versions.current(config, chain)
    if status.whole and status.name == release.name:
        return []
    running = status.manifest.files if status.manifest else {}
    changed = sorted(name for name, data in release.files.items() if running.get(name) != versions.sha256(data))
    return changed or [note.path.relative_to(chain).as_posix() for note in status.problems] or [release.name]


def _mark_plugin_chain(core, plugin_ver) -> None:
    """Add the plugin's install of this config folder's main chain to the install registry. Never raises.

    The owner record next to the copies (.chain-owner.json, read when the plugin is
    removed) is written with the version folder, before the switch (hook_versions.prepare).
    """
    versions = _hook_versions()
    if core is None or versions is None:
        return
    root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    try:
        versions.append_install_record(core.os_data_dir(), {
            "host": "cc", "kind": "plugin", "config_dir": str(core.cc_config_dir()), "version": plugin_ver or "",
            "baseline": root, "cc_version": _cc_version(versions)})
    except OSError:
        pass


def _chain_owner(notice, core) -> str:
    """Who owns this config folder's main chain, for the plugin's purposes: "source", "plugin" or "".

    hook_core.main_chain_owner decides, the same rule as the orphan check: the
    owner record, or for a chain installed before owner records the older rule
    in the data directory. With no record and no data directory to apply that
    rule to (or no hook_core), ownership is unknown, and unknown counts as
    "source": the plugin leaves copies it cannot prove are not someone else's.
    """
    if notice is None:
        return ""
    try:
        data_dir = notice.os_data_dir()
    except OSError:
        data_dir = None
    owner = core.main_chain_owner(data_dir) if core is not None else {}
    if not owner and (core is None or data_dir is None):
        return "source"
    return str(owner.get("installed_by") or "")


def _sync_and_check(notice, plugin_ver, state: dict):
    """Converge the main chain; returns the scripts still stale afterwards.

    Who owns the chain is asked first: a chain a source install owns is never written
    by the plugin, whatever version either is (W5).
    """
    core = _hook_core(notice)
    owner = _chain_owner(notice, core)
    if owner in ("source", "package"):
        return []
    _sync_main_chain(core, owner)
    remaining = _main_chain_diff(core)
    if remaining:
        state = dict(state)
        state["sync_failed"] = {"n": len(remaining), "files": remaining[:20],
                                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        _write_install_state(notice, state)
    else:
        _mark_plugin_chain(core, plugin_ver)
        if state.get("sync_failed"):
            state = {k: v for k, v in state.items() if k != "sync_failed"}
            _write_install_state(notice, state)
    return remaining


def _read_payload() -> dict:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")  # the host sends UTF-8; Windows' default is the ANSI code page
        payload = json.loads(raw) if raw and raw.strip() else {}
    except Exception:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _show(notice, payload: dict, catalog_id: str, params: dict, key: str, variant: str = "",
          *, to_model: bool = True) -> None:
    """One local line for this session start (once per session per key)."""
    if notice is None:
        return
    source = str(payload.get("source") or "startup")
    got = notice.claim_local(
        catalog_id, params, host="cc", session_id=str(payload.get("session_id") or ""),
        cwd=str(payload.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key=key, variant=variant, reliable=source == "startup",
    )
    if got:
        notice.emit("cc", "SessionStart", user_text=got[0], model_text=got[1] if to_model else "")


def _install(notice, payload: dict, plugin_ver, installed_ver, state: dict) -> dict:
    """Run pip once (or report the recorded failure); returns the new install state."""
    fresh = installed_ver is None
    now = time.time()
    interpreter = sys.executable
    version = plugin_ver or "?"

    if (state.get("phase") == "failed" and state.get("interpreter") == interpreter
            and state.get("plugin_version") == plugin_ver
            and now - float(state.get("failed_at_ts") or 0) < RETRY_AFTER_FAILURE_S):
        reason = str(state.get("reason") or "unknown")
        _show(notice, payload, "install_failed", {"py": _python_version()},
              f"install_failed:{version}:{reason}:{state.get('err_hash') or ''}", reason)
        return state

    if state.get("phase") == "installing" and state.get("plugin_version") == plugin_ver:
        started = float(state.get("started_at") or 0)
        running = now - started < (notice.INSTALL_STALE_S if notice else 300)
        if running and state.get("pid") != os.getpid() and _pid_alive(state.get("pid")):
            return state  # another session start is installing; session_bootstrap says so
        attempt = int(state.get("attempt") or 1) + 1
    else:
        attempt = 1

    # Written before any network work, so a concurrent session start can tell
    # "installing" from "service not running".
    state = {"phase": "installing", "plugin_version": plugin_ver, "interpreter": interpreter,
             "started_at": now, "attempt": attempt, "pid": os.getpid()}
    _write_install_state(notice, state)

    reason = _preflight_failure()
    error = ""
    if reason is None:
        ok, error = _pip_install(upgrade=not fresh)
        elsewhere = not ok and _failure_reason(error or "") == "pep668" and _runs_from_user_directory(fresh)
        if elsewhere:
            ok, error = _pip_install(upgrade=not fresh, user=True)
        if ok:
            state = {"phase": "installed", "plugin_version": plugin_ver, "interpreter": interpreter,
                     "finished_at": time.time(), "attempt": attempt}
            _write_install_state(notice, state)
            if fresh and elsewhere:
                _show(notice, payload, "install_done", {"ver": f"v{version}", "dir": _user_directory()},
                      f"install_done:{version}", "user")
            elif fresh:
                _show(notice, payload, "install_done", {"ver": f"v{version}"}, f"install_done:{version}")
            else:
                _show(notice, payload, "install_upgraded", {"ver": f"v{version}", "old": f"v{installed_ver}"},
                      f"install_upgraded:{installed_ver}:{version}")
            return state
        reason = _failure_reason(error or "")
        sys.stderr.write(f"[AI Team OS] pip failed ({reason}): {(error or '')[-300:]}\n")
        sys.stderr.write(f"[AI Team OS] retry by hand: {interpreter} -m pip install --upgrade {GITHUB_URL}\n")
    err_hash = hashlib.sha256(f"{reason}\n{(error or '').strip()[-300:]}".encode("utf-8", "replace")).hexdigest()[:8]
    state = {"phase": "failed", "plugin_version": plugin_ver, "interpreter": interpreter,
             "reason": reason, "err_hash": err_hash, "failed_at_ts": time.time(),
             "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "attempt": attempt}
    _write_install_state(notice, state)
    _show(notice, payload, "install_failed", {"py": _python_version()},
          f"install_failed:{version}:{reason}:{err_hash}", reason)
    return state


def main():
    # Diagnostics go to stderr; stdout is reserved for the hook-result JSON.
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:
            pass

    # Loading the path resolver must leave even the plugin's bytecode cache alone.
    previous_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        notice = _user_notice()
        core = _hook_core(notice)
    finally:
        sys.dont_write_bytecode = previous_bytecode
    if core is not None and (core.chain_owner() or {}).get("installed_by") == "package":
        return

    # Self-heal: converge the plugin manifest to this interpreter's absolute path.
    _self_heal_interpreter()
    payload = _read_payload()
    _prepare_data_dir(core)
    plugin_ver = _plugin_version()
    installed_ver = _installed_version()

    fresh = installed_ver is None
    behind = fresh or (
        plugin_ver is not None
        and installed_ver is not None
        and _version_tuple(plugin_ver) > _version_tuple(installed_ver)
    )

    if not behind:
        # Current version: a plugin-owned runtime chain must also match the plugin
        # byte for byte, or the hooks that actually run are older than the plugin.
        # A source install keeps its own copies (install.py --update refreshes them).
        stale = [] if _chain_owner(notice, core) == "source" else _main_chain_diff(core)
        if not stale and _main_chain_registered(core):
            return  # zero output
        state = notice.read_install_state() if notice else {}
        posted = _posted_from_plugin() if stale else set()
        remaining = _sync_and_check(notice, plugin_ver, state)
        if stale and not remaining and _posted_from_plugin() - posted:
            # This session has none of them. The entry's note for the model is about missing tools, which it has.
            _show(notice, payload, "install_done", {"ver": f"v{plugin_ver}"}, f"install_done:{plugin_ver}",
                  to_model=False)
        elif stale and not remaining:
            digest = hashlib.sha256("\n".join(stale).encode("utf-8")).hexdigest()[:8]
            _show(notice, payload, "installed_copy_synced", {"n": str(len(stale))},
                  f"installed_copy_synced:{digest}")
        return

    state = notice.read_install_state() if notice else {}
    held = "" if fresh else _upgrade_held(notice, core)
    if held:
        # A package that is not this self-heal's is never replaced; the line shows under --debug.
        sys.stderr.write(f"[AI Team OS] plugin v{plugin_ver} is ahead of the aiteam package v{installed_ver}, "
                         f"which the plugin does not upgrade: {held}\n")
    else:
        state = _install(notice, payload, plugin_ver, installed_ver, state)
        if state.get("phase") == "installing":
            return  # another session start owns this install
    # Register/refresh the absolute-path runtime main chain (Windows-safe, dedup-able).
    _sync_and_check(notice, plugin_ver, state)


if __name__ == "__main__":
    # Always exit 0: the cross-platform launcher in hooks.json chains a fallback
    # interpreter with `||`, so a non-zero exit here would re-run the whole thing.
    # A failed auto-install must never block the session either (SessionStart).
    try:
        main()
    except Exception:
        pass
