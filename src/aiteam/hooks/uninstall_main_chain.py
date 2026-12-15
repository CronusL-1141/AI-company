#!/usr/bin/env python3
"""Remove the global hook chain a removed or disabled plugin left behind (E06).

The plugin's auto_install copies its hooks to ``<CC dir>/hooks/ai-team-os/`` and
registers them in ``<CC dir>/settings.json``. Uninstalling the plugin removes
neither, so every later session keeps running them. The plugin's MCP tools are
gone by then, so this script travels with the chain itself.

Two steps, like every conversation-authorised write (docs/user-notice-design.md §5.9):

    python3 uninstall_main_chain.py
        Preview (read-only): every settings.json hook entry that runs a script of
        the chain, every file in the folder that goes and every one that stays,
        and a token.

    python3 uninstall_main_chain.py --apply <token> --user-quote "<the user's words>"
        Recomputes the preview; refuses if anything changed or the token is
        older than 10 minutes. Backs up settings.json next to itself
        (settings.json.bak-aiteam-<UTC time>), removes those entries, then the
        chain's files (every version folder by its manifest, the entry stubs,
        CURRENT, the owner record; docs/atomic-install-design.md §3.6), and
        records the consent for the OS ledger. Files in the folder the OS did not
        write stay and are named, so the folder may stay with them.

It removes only a chain the plugin installed: the owner record next to the
copies (.chain-owner.json) says so, or for a chain installed before owner
records existed the older record in the OS data folder does (hook_core
main_chain_owner). It refuses for a source install (scripts/uninstall.py in the
checkout owns that chain) and for a chain nothing records an owner of, while
the plugin is installed and enabled (nothing is orphaned), when settings.json
cannot be parsed, and when the folder is at or under a link (the user's own
arrangement: managed_paths, the one link rule, writes and deletes nothing there).

The token has no secret: it is a timestamp plus a hash of the previewed
content, so it guarantees "what was previewed is what gets changed", not "the
user saw it"; anyone who can read a preview can re-stamp it, and the user quote
cannot be verified. The consent goes to the API first (no hook runs after the
chain is removed), and to the local record file only when the API is down.
Standard library only; prints one JSON document.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import time
import urllib.request
from pathlib import Path

RUNTIME_HOOKS_DIRNAME = "ai-team-os"
PLUGIN_KEY_PREFIX = "ai-team-os@"
TOKEN_TTL_S = 600
API_TIMEOUT_S = 2.0
MAX_QUOTE_CHARS = 120  # CJK is 3 bytes each: the consent record must stay one 1KB line


def _notice():
    """The shared notice module next to this file (for the consent record); None if missing."""
    module = sys.modules.get("user_notice")
    if module is not None:
        return module
    path = Path(__file__).resolve().with_name("user_notice.py")
    try:
        spec = importlib.util.spec_from_file_location("user_notice", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["user_notice"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("user_notice", None)
        return None


def _hook_core():
    """The shared hook core next to this file (its path section); None if missing."""
    module = sys.modules.get("hook_core")
    if module is not None:
        return module
    path = Path(__file__).resolve().with_name("hook_core.py")
    try:
        spec = importlib.util.spec_from_file_location("hook_core", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    return sys.modules.setdefault("hook_core", module)


def _path_core():
    core = _hook_core()
    if core is None:
        raise FileNotFoundError("hook_core.py next to this script could not be loaded")
    return core


def _versions():
    """The version store next to this file (hook_versions.py, with managed_paths); loaded before anything goes."""
    module = sys.modules.get("hook_versions")
    if module is None:
        spec = importlib.util.spec_from_file_location("hook_versions", Path(__file__).resolve().with_name(
            "hook_versions.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules["hook_versions"] = module
        spec.loader.exec_module(module)
    return module


def cc_config_dir() -> Path:
    return _path_core().cc_config_dir()


def os_data_dir() -> Path:
    """The OS data directory; FileNotFoundError (hook_core.DataDirMissing) when there is none."""
    return _path_core().os_data_dir()


def _data_dir() -> Path | None:
    """The OS data directory; None when it cannot be found."""
    try:
        return os_data_dir()
    except OSError:
        return None


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_settings(path: Path) -> tuple[dict, str]:
    """settings.json as a dict, and an error when it exists but cannot be used."""
    if not path.exists():
        return {}, ""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return {}, f"{path} cannot be read as JSON ({type(exc).__name__}); fix it first, then preview again."
    if not isinstance(value, dict):
        return {}, f"{path} is not a JSON object; fix it first, then preview again."
    return value, ""


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _chain_names(config: Path, chain: Path) -> set[str]:
    """Every script name some version folder of the chain records: the registrations that are the chain's."""
    versions = _versions()
    return {file for name in versions.version_names(config, chain)
            if (manifest := versions.read_manifest(config, chain, name)) for file in manifest.files}


def _name_in(chain: Path, path: Path) -> str:
    """How the preview names a file: relative to the chain folder (forward slashes), whether it goes or stays."""
    try:
        return path.relative_to(chain).as_posix()
    except ValueError:
        return str(path)


def _plugin_state(config: Path) -> str:
    """"active", "disabled" or "removed"."""
    plugins = _read_json(config / "plugins" / "installed_plugins.json").get("plugins")
    keys = [key for key in plugins if isinstance(key, str) and key.startswith(PLUGIN_KEY_PREFIX)] \
        if isinstance(plugins, dict) else []
    if not keys:
        return "removed"
    enabled = _read_json(config / "settings.json").get("enabledPlugins")
    if isinstance(enabled, dict) and any(enabled.get(key) is False for key in keys):
        return "disabled"
    return "active"


def _without_chain(settings: dict, names: set[str]) -> tuple[dict, list[dict]]:
    """settings with every hook entry that runs a chain script of ``names`` removed, and the removed entries."""
    versions = _versions()
    rest, _added, removed = versions.merge_registration(
        settings, [], lambda command: versions.hook_script(command, RUNTIME_HOOKS_DIRNAME) in names)
    return rest, removed


def plan() -> dict:
    """Everything the preview shows; the token covers all of it."""
    config = cc_config_dir()
    settings_path = config / "settings.json"
    chain_dir = _path_core().cc_main_chain_dir()
    versions = _versions()
    refusal = ""
    settings, settings_error = _read_settings(settings_path)
    seen = versions.managed_paths.inspect(config, chain_dir)
    if settings_error:
        # Without a readable settings.json the entries cannot be removed, and
        # deleting the folder alone would leave registrations pointing at nothing.
        refusal = settings_error
    elif seen.kind == "linked":
        refusal = (f"{chain_dir} is at or under a symbolic link ({versions.managed_paths.describe_link(seen.link)}), "
                   "not the folder the plugin created; remove or replace it by hand after checking where it points.")
    elif (_path_core().chain_owner() or {}).get("installed_by") == "package":
        refusal = ("The desktop app owns this Claude Code profile. Manage its connection in the desktop app.")
    elif (data_dir := _data_dir()) is None:
        refusal = ("The OS data folder cannot be found, so it is unknown whether a source install owns "
                   "this chain; run aiteam paths --locate and sort that out first.")
    elif (owner := _path_core().main_chain_owner(data_dir).get("installed_by")) == "source":
        refusal = ("This chain belongs to a source install: remove it with scripts/uninstall.py "
                   "in the checkout it was installed from.")
    elif owner != "plugin":
        refusal = (f"Nothing records who installed this chain (no {_path_core().CHAIN_OWNER_FILE} next to "
                   "it, and no older record in the OS data folder), so it is not taken for the plugin's; "
                   "run aiteam paths to see what this folder holds.")
    elif _plugin_state(config) == "active":
        refusal = ("The plugin is installed and enabled, so its chain is not left over; it would be "
                   "put back at the next session start.")
    names = _chain_names(config, chain_dir) if seen.kind != "linked" else set()
    _rest, removed = _without_chain(settings, names)
    removal = versions.removal(config, chain_dir) if seen.kind == "other" else versions.Removal()
    files = [{"name": _name_in(chain_dir, path), "sha256": _sha256(path), "unrecognized": False}
             for path in removal.files if "__pycache__" not in path.parts]
    files += [{"name": _name_in(chain_dir, note.path), "sha256": "", "unrecognized": True} for note in removal.kept]
    warnings = []
    if removal.kept:
        warnings.append("These are not files the OS wrote, so they stay (the folder too, with them): "
                        + "; ".join(map(str, removal.kept)))
    return {
        "settings": str(settings_path),
        "settings_sha256": _sha256(settings_path),
        "folder": str(chain_dir),
        "entries": removed,
        "files": files,
        "plugin": _plugin_state(config),
        "warnings": warnings,
        "refusal": refusal,
    }


def _token(current: dict, issued: int) -> str:
    body = json.dumps({key: current[key] for key in ("settings", "settings_sha256", "folder", "entries", "files")},
                      sort_keys=True, ensure_ascii=False)
    return f"{issued}.{hashlib.sha256(f'{issued}|{body}'.encode()).hexdigest()[:32]}"


def preview(now: float | None = None) -> dict:
    current = plan()
    nothing = not current["entries"] and not current["files"]
    token = "" if current["refusal"] or nothing else _token(current, int(now if now is not None else time.time()))
    return {"mode": "preview", **current, "nothing_to_do": nothing, "confirm_token": token,
            "expires_in_s": TOKEN_TTL_S if token else 0}


def apply(token: str, user_quote: str, now: float | None = None) -> dict:
    quote = (user_quote or "").strip()
    if not quote:
        return {"success": False, "error": "--user-quote is required: the user's own words approving the preview."}
    moment = now if now is not None else time.time()
    current = plan()
    if current["refusal"]:
        return {"success": False, "error": current["refusal"]}
    issued_text = (token or "").partition(".")[0]
    if not issued_text.isdigit():
        return {"success": False, "error": "The token is malformed; run the preview again."}
    if not 0 <= moment - int(issued_text) <= TOKEN_TTL_S:
        return {"success": False, "error": "The token has expired (10 minutes); run the preview again."}
    if _token(current, int(issued_text)) != token:
        return {"success": False, "error": "Something changed since the preview; run it again and show it to the user."}

    settings_path = Path(current["settings"])
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(moment))
    _hook_core()  # load every module before the folder (and the module files) goes away
    notice = _notice()
    versions = _versions()
    backup = ""
    error = ""
    settings_changed = False
    folder = Path(current["folder"])
    config = settings_path.parent
    removed_files = 0
    try:
        if current["entries"]:  # withdrawn first: no registration is left pointing at a removed stub
            names = _chain_names(config, folder)
            outcome = versions.update_json(config, settings_path, lambda settings: _without_chain(settings, names)[0],
                                           key="hooks", backup=f".bak-aiteam-{stamp}")
            if outcome.state not in ("written", "unchanged"):
                raise OSError(outcome.reason)
            backup = str(outcome.backup or "")
            settings_changed = outcome.state == "written"
        removed = versions.remove(config, folder, registration_file=settings_path)  # waits for the withdrawal
        in_use = [note for note in removed.kept if note.state == "in_use" and note.path == folder]
        if in_use:
            raise OSError(str(in_use[0]))
        removed_files = len([path for path in removed.files if "__pycache__" not in path.parts])
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
    data = {
        "change": "remove_main_chain", "notice_key": "orphan_main_chain", "host": "cc",
        "tool": "uninstall_main_chain.py", "settings": str(settings_path), "backup": backup,
        "settings_changed": settings_changed, "entries_removed": len(current["entries"]) if settings_changed else 0,
        "folder_removed": str(folder) if versions.managed_paths.inspect(config, folder).kind == "absent" else "",
        "files_removed": removed_files,
        "user_quote": quote[:MAX_QUOTE_CHARS],
    }
    if error:
        data.update(status="partial" if settings_changed else "failed", error=error[:300])
    recorded = _record(notice, data, clear=not error)
    if error:
        return {"success": False, "mode": "applied", **data, "consent_recorded": recorded,
                "hint": "The backup of settings.json (if any) is next to it; nothing else was changed."}
    return {"success": True, "mode": "applied", **data, "consent_recorded": recorded}


def _post(url: str, body: dict | None) -> bool:
    """POST to the API through hook_core's opener, like every hook: the loopback is
    reached directly, and the request declares the interface contract. Without the core,
    a plain opener that never uses a proxy."""
    # ASCII escapes, not raw UTF-8: a lone surrogate has no UTF-8 form and would stop
    # the request here; escaped, it reaches the API, which replaces it for this route.
    data = json.dumps(body or {}).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
    core = _hook_core()
    opener = core.api_opener() if core is not None else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=API_TIMEOUT_S) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def _record(notice, data: dict, *, clear: bool) -> str:
    """Record the consent: the API first (no hook runs after the chain is gone), else the local file.

    Returns "api", "local" or "none". The record is user_notice's one consent
    shape; without user_notice nothing can be recorded.
    """
    if notice is None:
        return "none"
    record = notice.consent_record("uninstall_main_chain.py", **data)
    base = notice.api_url()  # hook_core's address, or its pinned copy without the core
    if _post(f"{base}/api/notices/consent", record):
        if clear:
            _post(f"{base}/api/notices/orphan_main_chain/clear", None)
        if clear:
            try:
                notice.clear_local("cc", "orphan_main_chain")
            except Exception:
                pass
        return "api"
    try:
        # The same record, without the host: the importer stamps it on the event.
        local = {key: value for key, value in record.items() if key != "host"}
        if not notice.append_record_line(notice.records_path("cc"), local):
            return "none"
        if clear:
            notice.clear_local("cc", "orphan_main_chain")
        return "local"
    except Exception:
        return "none"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--apply", metavar="TOKEN", default="")
    parser.add_argument("--user-quote", default="")
    args = parser.parse_args(argv)
    result = apply(args.apply, args.user_quote) if args.apply else preview()
    if hasattr(sys.stdout, "reconfigure"):  # the host reads UTF-8; Windows' default is the ANSI code page
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0 if result.get("success", True) else 1


if __name__ == "__main__":
    sys.exit(main())
