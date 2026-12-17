#!/usr/bin/env python3
"""AI Team OS - harness-neutral hook core shared by every harness entry script.

Most blocks below are **verbatim** extractions from ``plugin/hooks/send_event.py``
(the frozen Claude Code entry): the size-guard constants, ``_trim_payload`` and
``_get_api_url`` (``AITEAM_API_URL``, then the port file found through the path
section, then the default port, at the address the path section spells).
``post_event`` is the POST-and-record tail of ``main()`` (its fallback branch,
:274-293) lifted into a function that takes its API URL instead of reading a
module global, and opens through ``open_api``. ``classify_post_failure`` is a verbatim copy of the one in
``hook_delivery.py``, the CC delivery module; ``post_event_detailed`` returns its
class so a harness can record why a POST failed without parsing stderr.

WHY THE DUPLICATION IS DELIBERATE - DO NOT "DE-DUPLICATE"
--------------------------------------------------------
``send_event.py`` imports only the path section of this module (``api_port_file``,
``cc_config_dir``, ``DataDirMissing``, ``DEFAULT_API_PORT`` and ``api_url_for``), so
the frozen entry and every other hook resolve the data and config directories and
the API's address from one definition (docs/config-dir-compat-design.md, I30b).
Requests to the API go through ``open_api`` / ``api_opener`` in the same section
(I30b too: a loopback host is reached directly, never through a proxy).
Everything else it keeps as its own verbatim copy, for two reasons:

1. **The CC entry is frozen.** ``scripts/hook_entry_freeze.json`` pins the sha256
   of ``plugin/hooks/send_event.py``; a machine check fails if it moves, so every
   change to it is a deliberate unfreeze with a recomputed golden. Importing more
   of this module would widen what the frozen file silently depends on; the
   equivalence tests pin the imported names to those five. The freeze is what
   lets the Codex work claim CC is untouched - a claim no diff review can make as
   cheaply.
2. **The Codex adapter needs the same core.** Its own entry script reuses these
   blocks, so they have to live somewhere importable that is not the frozen file.

Equivalence between the two copies is not left to good intentions: the tests in
``tests/unit/hooks/test_hook_core_equivalence.py`` push the same stdin through the
``send_event.py`` subprocess and through this module and require the POST bodies to
be byte-identical, and they assert each block's source text still occurs verbatim
inside ``send_event.py``. Change one side and they go red.

This file is also kept byte-identical across its copies (``plugin/hooks/`` and
``src/aiteam/hooks/``, machine-checked by I1 in ``scripts/check_invariants.sh``),
the same rule that governs every other hook script in this repository.

Three blocks are not extractions. The path section resolves the OS data
directory, the Claude Code config folder and the Codex home, and holds the
address clients reach the API at, the opener they reach it through and the
interface contract that opener declares; it is the only place in the repository
that spells those locations (I30, I30b), and package code reads it through
``aiteam.paths``. ``InvocationAudit`` is shared by the unread
entries with an explicit host so their state directories stay separate, and
``_sanitize_inline``, the single cleaner every
hook applies to text other people wrote (channel messages, memories, briefings,
task memos) before it goes into a model's context. It lives here so no hook
writes its own; ``scripts/check_invariants.sh`` (I24) fails if a second
definition appears anywhere else. The direction-memory section after it is the one
fetch and render behind every injection of the direction layer (the Claude Code
session brief and sub-agent context, the Codex session start); each entry passes
only its header, bullet and overflow line. The watermark section after it (how full a
sub-agent's context is, and the two reuse thresholds) is not an extraction
either: it is the single implementation, which package code imports from here
because hooks cannot import the package.
``run_and_exit`` at the very end is how a hook whose fetch may outlive its
answer ends its process (no interpreter teardown; the section says why).

Not extracted on purpose (harness-specific, stays in each entry script):
``_INERT_TOOLS`` / ``_is_inert`` (the tool set differs per harness),
``_resolve_cc_team_name`` and ``_yield_if_superseded`` (both Claude Code only).

Note: standard library only, no third-party packages - a harness may invoke this
from any Python environment.
"""

import errno
import http.client
import ipaddress
import json
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, NoReturn

# ---------------------------------------------------------------------------
# Paths (docs/config-dir-compat-design.md §2, §5.1)
#
# Three kinds of directory, each with its own owner:
# * the OS data directory: machine-wide, shared by Claude Code and Codex;
# * the Claude Code config folder: per session (CLAUDE_CONFIG_DIR, else the default);
# * the Codex home: per install (CODEX_HOME, else the default).
# These constants are the only spellings of those locations in the repository
# (I30); everything else derives from them. Nothing here creates, moves or caches
# a location: a hook is a short process, and the API resolves the data directory once
# at startup and the config folder per request. Only installers create the data
# directory (the list is in aiteam.paths).
# ---------------------------------------------------------------------------

LEGACY_DATA_DIR = "~/.claude/data/ai-team-os"
DEFAULT_DATA_DIR = "~/.aiteam"
CC_DEFAULT_CONFIG_DIR = "~/.claude"
CC_DEFAULT_GLOBAL_CONFIG = "~/.claude.json"
CODEX_DEFAULT_HOME = "~/.codex"

DATA_DIR_ENV = "AITEAM_DATA_DIR"
DATA_DIR_MODES = ("env", "canonical", "legacy", "conflict", "missing")
DB_NAME = "aiteam.db"
# A migrated legacy directory left as a plain directory (where a link cannot be
# made) holds only this file, naming the new location.
MOVED_MARKER = "MOVED-TO"
_SQLITE_MAGIC = b"SQLite format 3\x00"


class DataDirCandidate(NamedTuple):
    """One place the resolver looked at; notices and ``aiteam paths`` show these.

    ``state``: "absent" (nothing there, or a dangling link), "database" (holds a
    file with the SQLite header; size is not looked at), "unreadable" (a database
    file is there but cannot be read, e.g. permissions: still somebody's data),
    "empty" (a directory without one), "stub" (a migrated directory holding
    ``MOVED_MARKER``) or "linked" (the legacy location and the canonical one are
    the same directory reached through a link: migrated).
    ``user_version`` comes from the database header, no connection is opened.
    """

    role: str
    path: str
    state: str
    db_size: int | None = None
    db_mtime: float | None = None
    user_version: int | None = None
    link_target: str = ""


class DataDirResolution(NamedTuple):
    """Where the OS data lives, how it was decided, and what was looked at.

    ``mode``: "env" (``AITEAM_DATA_DIR`` is set, taken as given), "canonical",
    "legacy" (the data is still in the old place and used there), "conflict"
    (both places hold a database; ``path`` is the canonical one) or "missing"
    (``path`` is where an installer would create it; it does not exist).
    """

    path: Path
    mode: str
    evidence: tuple[DataDirCandidate, ...]


class DataDirMissing(FileNotFoundError):  # noqa: N818 - the name the design and notices use
    """No OS data directory. Run time never creates one: an empty one would be
    taken for "no data" (docs/config-dir-compat-design.md §2).

    A FileNotFoundError on purpose: code that already treats a missing file as
    "nothing there" (``except OSError``) degrades the same way, without creating
    the directory to put the file in.
    """

    def __init__(self, resolution: DataDirResolution) -> None:
        self.resolution = resolution
        checked = "; ".join(f"{c.path} ({c.state})" for c in resolution.evidence)
        super().__init__(
            errno.ENOENT,
            "AI Team OS data directory not found and not created at run time. "
            f"Checked: {checked}. Run: aiteam paths --locate",
        )

    def __reduce__(self):
        return (type(self), (self.resolution,))


def _expand(spelling: str) -> Path:
    return Path(os.path.expanduser(spelling))


def _env_path(name: str) -> Path | None:
    """A non-blank environment value as a path (``~`` expanded); blank is unset."""
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else None


def inspect_data_dir(role: str, path: Path) -> DataDirCandidate:
    """Classify one location by looking only: no mkdir, no sqlite connection."""
    target = ""
    try:
        if os.path.islink(path):
            target = os.readlink(path)
        is_dir = os.path.isdir(path)
    except OSError:
        is_dir = False
    if not is_dir:
        return DataDirCandidate(role, str(path), "absent", link_target=target)
    database = path / DB_NAME
    try:
        with open(database, "rb") as handle:
            header = handle.read(64)
        info = os.stat(database)
    except FileNotFoundError:
        header, info = b"", None
    except OSError:
        return DataDirCandidate(role, str(path), "unreadable", link_target=target)
    if info is not None and header[:16] == _SQLITE_MAGIC:
        version = int.from_bytes(header[60:64], "big") if len(header) == 64 else None
        return DataDirCandidate(role, str(path), "database", info.st_size, info.st_mtime, version, target)
    state = "stub" if os.path.exists(path / MOVED_MARKER) else "empty"
    return DataDirCandidate(role, str(path), state, link_target=target)


def _same_directory(legacy_path: Path, canonical_path: Path, legacy: DataDirCandidate,
                    canonical: DataDirCandidate) -> bool:
    """Are the two locations one directory reached through a link (the migrated form)?

    By identity (device and inode, ``samefile``), not by spelling: a link written
    with another letter case on a case-insensitive disk, or a link from the
    neutral directory back to the old one, is still the same directory and must
    not read as two databases. A dangling legacy link counts when it names the
    canonical location.
    """
    if not (legacy.link_target or canonical.link_target):
        return False
    try:
        return os.path.samefile(legacy_path, canonical_path)
    except OSError:
        return bool(legacy.link_target) and os.path.realpath(legacy_path) == os.path.realpath(canonical_path)


_API_DATA_DIR: DataDirResolution | None = None


@contextmanager
def bind_api_data_dir(selected: DataDirResolution) -> Iterator[None]:
    """Keep the API's startup choice for its entire lifespan, including request and worker threads.

    Closing even a read-only file handle opened by inspect_data_dir drops the process's
    POSIX locks on that database. Another SQLite process can then unlink our live WAL.
    """
    global _API_DATA_DIR  # noqa: PLW0603 - one database per API process
    previous, _API_DATA_DIR = _API_DATA_DIR, selected
    try:
        yield
    finally:
        _API_DATA_DIR = previous


def resolve_data_dir() -> DataDirResolution:
    """Find the OS data directory (docs/config-dir-compat-design.md §5.1).

    ``AITEAM_DATA_DIR`` wins as given. Otherwise the canonical directory is used
    when it exists, unless it holds no database while the legacy one does (then
    the data decides: legacy). A legacy location that links to the canonical one,
    or is a stub, counts as migrated. Both holding a database is a conflict.
    """
    if selected := _API_DATA_DIR:
        return selected
    canonical_path = _expand(DEFAULT_DATA_DIR)
    legacy_path = _expand(LEGACY_DATA_DIR)
    canonical = inspect_data_dir("canonical", canonical_path)
    legacy = inspect_data_dir("legacy", legacy_path)
    if _same_directory(legacy_path, canonical_path, legacy, canonical):
        legacy = legacy._replace(state="linked", db_size=None, db_mtime=None, user_version=None)
    configured = _env_path(DATA_DIR_ENV)
    if configured is not None:
        return DataDirResolution(configured, "env", (inspect_data_dir("env", configured), canonical, legacy))
    evidence = (canonical, legacy)
    legacy_db = legacy.state == "database"
    if canonical.state == "database" and legacy_db:
        return DataDirResolution(canonical_path, "conflict", evidence)
    # An empty canonical directory never hides data the legacy one may still hold.
    if (canonical.state == "database" or (canonical.state == "empty" and legacy.state != "unreadable")) \
            and not legacy_db:
        return DataDirResolution(canonical_path, "canonical", evidence)
    if legacy_db:
        return DataDirResolution(legacy_path, "legacy", evidence)
    # The config folder may have moved and taken the old data directory with it.
    moved = cc_config_dir() / "data" / "ai-team-os"
    if os.path.abspath(moved) != os.path.abspath(legacy_path):
        evidence += (inspect_data_dir("config", moved),)
    return DataDirResolution(canonical_path, "missing", evidence)


def os_data_dir() -> Path:
    """The OS data directory; raises ``DataDirMissing`` instead of inventing one."""
    resolution = resolve_data_dir()
    if resolution.mode == "missing":
        raise DataDirMissing(resolution)
    return resolution.path


def create_data_dir_if_absent() -> tuple[DataDirResolution, bool]:
    """Installers only (the list is in aiteam.paths): the data directory, created
    only when nothing exists anywhere (docs/config-dir-compat-design.md §5.2).

    Returns the resolution afterwards and whether this call created the
    directory. An explicit ``AITEAM_DATA_DIR`` may be created. A legacy or
    conflicting directory is used as it is, and a missing one with traces left
    elsewhere (a database, readable or not, a stub, a link) is not replaced by an empty one: the
    caller reports the resolution instead.
    """
    resolution = resolve_data_dir()
    if resolution.mode == "env" and not resolution.path.is_dir():
        resolution.path.mkdir(parents=True, exist_ok=True)
        return resolution, True
    if resolution.mode != "missing":
        return resolution, False
    if any(c.state not in ("absent", "empty") for c in resolution.evidence):
        return resolution, False
    resolution.path.mkdir(parents=True, exist_ok=True)
    return resolve_data_dir(), True


# The API is one process serving the sessions of every config folder. While it
# handles a request it binds the folder of the session the request is about
# (aiteam.api.cc_config_scope), and cc_config_dir() and everything derived from it
# answer for that session. Nothing else binds: a hook or a CLI is its own session
# and reads its own environment.
_BOUND_CC_CONFIG_DIR: ContextVar[Path | None] = ContextVar("aiteam_bound_cc_config_dir", default=None)


def own_cc_config_dir() -> Path:
    """This process's config folder: ``CLAUDE_CONFIG_DIR`` when non-blank, else the default."""
    return _env_path("CLAUDE_CONFIG_DIR") or _expand(CC_DEFAULT_CONFIG_DIR)


def cc_config_dir() -> Path:
    """Claude Code's config folder: the one bound for this request (API only), else this process's own."""
    return _BOUND_CC_CONFIG_DIR.get() or own_cc_config_dir()


def bind_cc_config_dir(folder: Path | None) -> Token:
    """API only: make ``cc_config_dir()`` answer ``folder`` in this context (None: the own one)."""
    return _BOUND_CC_CONFIG_DIR.set(folder)


def unbind_cc_config_dir(token: Token) -> None:
    """Undo the ``bind_cc_config_dir`` call that returned ``token``."""
    _BOUND_CC_CONFIG_DIR.reset(token)


def cc_global_config() -> Path:
    """Claude Code's global config file (MCP servers live there).

    Inside a configured folder; without one it sits next to the default folder,
    not inside it. Always this process's own: the API binds the folder only, and
    reads no global config.
    """
    return _cc_global_config(_env_path("CLAUDE_CONFIG_DIR"))


def cc_global_config_for(folder: Path) -> Path:
    """Global config for a selected logical folder, before its aliases are resolved."""
    if folder == _expand(CC_DEFAULT_CONFIG_DIR) and folder != _env_path("CLAUDE_CONFIG_DIR"):
        return _cc_global_config(None)
    return _cc_global_config(folder)


def _cc_global_config(configured: Path | None) -> Path:
    if configured is None:
        return _expand(CC_DEFAULT_GLOBAL_CONFIG)
    return configured / os.path.basename(CC_DEFAULT_GLOBAL_CONFIG)


_MAIN_CHAIN_PARTS = ("hooks", "ai-team-os")


def cc_main_chain_dir() -> Path:
    """Where the installers keep this config folder's runtime hook copies (the main chain)."""
    return cc_config_dir().joinpath(*_MAIN_CHAIN_PARTS)


def cc_main_chain_command_dir() -> str:
    """The main chain directory as the installers spell it in settings.json commands.

    POSIX: ``${CLAUDE_CONFIG_DIR:-<default folder>}/hooks/ai-team-os``. Claude Code
    runs hook commands through ``sh -c``, which expands it, so a config folder that
    is moved and pointed at with the variable keeps running its own copies.
    Windows: the absolute path, since a POSIX shell is not guaranteed there.
    """
    if os.name == "nt":
        return cc_main_chain_dir().as_posix()
    default = CC_DEFAULT_CONFIG_DIR.replace("~", "$HOME", 1)
    return "/".join(("${CLAUDE_CONFIG_DIR:-" + default + "}", *_MAIN_CHAIN_PARTS))


# Who installed this config folder's main chain (docs/config-dir-compat-design.md
# §4.3): a record next to the copies, so it moves with them. Written by the
# installers through hook_versions ("source", "plugin", or "package", with
# ``previous``, the version a rollback returns to); read by the orphan check,
# the install detection, the copy check and the left-over chain removal. Missing
# means unknown, never "plugin". This section only reads it.
CHAIN_OWNER_FILE = ".chain-owner.json"
_LEGACY_CHAIN_OWNERS = ("source", "plugin")
CHAIN_OWNERS = (*_LEGACY_CHAIN_OWNERS, "package")


def _json_object(path: Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def chain_owner() -> dict | None:
    """This config folder's main chain owner record, or None when there is none to go by."""
    record = _json_object(cc_main_chain_dir() / CHAIN_OWNER_FILE)
    return record if record is not None and record.get("installed_by") in CHAIN_OWNERS else None


def main_chain_owner(data_dir: Path | None = None) -> dict:
    """Who installed this config folder's main chain; {} when nothing says.

    The owner record decides. A chain installed before owner records existed keeps
    the older machine-wide rule for one release (§10 item 3): ``install_path.txt``
    in the data directory (``data_dir``, else the resolved one) means a source
    install, else ``main-chain.json`` there says what it says. Without a data
    directory only the record can answer.
    """
    owner = chain_owner()
    if owner is not None:
        return owner
    try:
        data_dir = os_data_dir() if data_dir is None else data_dir
    except OSError:
        return {}
    if (data_dir / "install_path.txt").exists():
        return {"installed_by": "source"}
    legacy = _json_object(data_dir / "main-chain.json") or {}
    return legacy if legacy.get("installed_by") in _LEGACY_CHAIN_OWNERS else {}


# Marketplace plugin keys of AI Team OS in Claude Code's plugin registry.
PLUGIN_KEY_PREFIX = "ai-team-os@"


def enabled_plugin_installs(config: Path | None = None) -> dict[str, list[str]]:
    """This config folder's installed, not-disabled AI Team OS plugins: {key: [install paths]}.

    A key counts while it is in plugins/installed_plugins.json and settings.json
    does not set it to false; a disabled key left by another marketplace does
    not outvote an enabled one. Unreadable files count as empty.
    """
    config = cc_config_dir() if config is None else config
    plugins = (_json_object(config / "plugins" / "installed_plugins.json") or {}).get("plugins")
    enabled = (_json_object(config / "settings.json") or {}).get("enabledPlugins")
    enabled = enabled if isinstance(enabled, dict) else {}
    found: dict[str, list[str]] = {}
    for key, entries in (plugins.items() if isinstance(plugins, dict) else ()):
        if not isinstance(key, str) or not key.startswith(PLUGIN_KEY_PREFIX) or enabled.get(key) is False:
            continue
        roots = [entry.get("installPath") for entry in (entries if isinstance(entries, list) else [entries])
                 if isinstance(entry, dict)]
        found[key] = [root for root in roots if isinstance(root, str) and root.strip()]
    return found


def source_checkout() -> Path | None:
    """The source checkout this installation came from: install_path.txt, else the package location."""
    try:
        candidate = Path((os_data_dir() / "install_path.txt").read_text(encoding="utf-8").strip())
        if candidate.is_dir() and (candidate / ".git").exists():
            return candidate
    except (OSError, ValueError):
        pass
    candidate = Path(__file__).resolve().parent.parent.parent.parent  # src/aiteam/hooks/ -> the checkout
    return candidate if (candidate / ".git").exists() else None


def loop_prompt() -> Path | None:
    """The installation's /loop maintenance prompt (loop.md), if one exists; nothing is installed here.

    The plugin root this hook runs from, the plugin next to this file, every
    enabled plugin install, the config folder, then the source checkout. A main
    chain copy has no CLAUDE_PLUGIN_ROOT, hence the registry.
    """
    candidates = []
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if plugin_root:
        candidates.append(Path(plugin_root).expanduser() / "loop.md")
    candidates.append(Path(__file__).resolve().parent.parent / "loop.md")
    config = cc_config_dir()
    candidates.extend(Path(root).expanduser() / "loop.md"
                      for roots in enabled_plugin_installs(config).values() for root in roots)
    candidates.append(config / "loop.md")
    checkout = source_checkout()
    if checkout is not None:
        candidates.append(checkout / "plugin" / "loop.md")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _utc_stamp() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# The install registry in the data directory: one record per install or update
# ({host, config_dir, kind, version, at, ...}; an update adds "migration", the
# outcome of its data directory migration, and "data_migrated_at" when it moved
# the data). Appended by the installers through hook_versions; for queries only: a
# moved folder makes a record stale, so nothing at run time decides by it; the
# data_dir_legacy notice only quotes the reason of the last migration attempt
# (docs/config-dir-compat-design.md §4.2, §5.3).
INSTALLS_FILE = "installs.json"
INSTALLS_KEPT = 200


def _install_records(path: Path) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as handle:
            records = json.load(handle)
    except (OSError, ValueError):
        return []
    return [record for record in records if isinstance(record, dict)] if isinstance(records, list) else []


def install_records() -> list[dict]:
    """The registry, oldest first; empty without a data directory or a readable file."""
    try:
        return _install_records(os_data_dir() / INSTALLS_FILE)
    except OSError:
        return []


def last_migration_attempt() -> dict | None:
    """The ``migration`` outcome of the newest install record that tried one; None when none did."""
    return next((record["migration"] for record in reversed(install_records())
                 if isinstance(record.get("migration"), dict)), None)


def codex_home(self_locate: bool = False, script: str | os.PathLike | None = None) -> Path:
    """The Codex home: ``CODEX_HOME`` when non-blank (``~`` expanded), else the default.

    With ``self_locate`` (hooks only), an unset variable is first inferred from
    where the running script is installed: ``<codex-home>/hooks/<adapter>/``, or a
    version folder of it, ``<codex-home>/hooks/<adapter>/versions/<version>/``
    (docs/atomic-install-design.md §3.6), custom homes included.
    """
    configured = _env_path("CODEX_HOME")
    if configured is not None:
        return configured
    if self_locate:
        here = Path(script if script is not None else __file__).resolve()
        if len(here.parents) > 4 and here.parents[1].name == "versions" and here.parents[3].name == "hooks":
            return here.parents[4]
        if len(here.parents) > 2 and here.parents[1].name == "hooks":
            return here.parents[2]
    return _expand(CODEX_DEFAULT_HOME)


def configured_codex_sqlite_home(home: Path, config: bytes, *, expand_user: bool) -> Path | None:
    """Resolve the top-level SQLite setting relative to its Codex config directory."""
    import tomllib

    directory = tomllib.loads(config.decode("utf-8")).get("sqlite_home")
    if directory is None:
        return None
    if not isinstance(directory, str) or "\0" in directory:
        raise ValueError("sqlite_home must be a path string")
    return _codex_sqlite_directory(home, directory, expand_user=expand_user)


def _codex_sqlite_directory(base: Path, directory: str, *, expand_user: bool) -> Path:
    # Codex expands bare ~ and ~/ paths. A leading ~name is a literal component.
    if directory == "~" or directory.startswith(("~/", f"~{os.sep}")):
        if not expand_user:
            raise ValueError("sqlite_home requires the Codex process's user home")
        return base / _expand(directory)
    return base / directory


def _hook_codex_sqlite_home(home: Path) -> Path:
    try:
        configured = configured_codex_sqlite_home(home, (home / "config.toml").read_bytes(), expand_user=True)
    except FileNotFoundError:
        configured = None
    except (OSError, ValueError, RecursionError):
        import logging

        logging.getLogger(__name__).warning("Unreadable or invalid Codex SQLite configuration; using Codex home")
        return home

    if configured is not None:
        return configured
    override = os.environ.get("CODEX_SQLITE_HOME", "").strip()
    return _codex_sqlite_directory(Path.cwd(), override, expand_user=True) if override else home


def codex_state_db_path(home: Path | None = None) -> Path:
    """State DB for the user config layer, with env and Codex home fallbacks.

    Config paths are relative to the config directory. Environment paths are
    relative to this process's cwd, as in Codex when both run in the same cwd.
    """
    directory = _hook_codex_sqlite_home(home if home is not None else codex_home())
    return Path(os.path.abspath(directory / "state_5.sqlite"))


# The MIGRATING lock a data directory migration holds (aiteam.data_dir_migration
# writes it): JSON {"pid", "host", "started_at"} in the directory being moved,
# live for MIGRATION_LOCK_TTL seconds since it was taken or last refreshed (the
# file's mtime: a long copy touches it) unless its process is gone on this host.
# Re-implemented here because hooks cannot import aiteam; a parity test holds
# the two readers equal.
MIGRATION_LOCK = "MIGRATING"
MIGRATION_LOCK_TTL = 30 * 60


def migration_lock(now: float | None = None) -> dict | None:
    """The live migration lock on the data directory (``{pid, host, started_at}``), or None.

    Looked for in the resolved, the canonical and the legacy location, since the
    directory moves while the lock sits in it. The migrating process itself is
    not locked out. Never raises.
    """
    import socket
    import time

    try:
        resolution = resolve_data_dir()
        places = [resolution.path] if resolution.mode != "missing" else []
        places += [_expand(DEFAULT_DATA_DIR), _expand(LEGACY_DATA_DIR)]
        host = socket.gethostname()
        now = time.time() if now is None else now
    except Exception:
        return None
    seen = set()
    for place in places:
        path = os.path.join(place, MIGRATION_LOCK)
        if path in seen:
            continue
        seen.add(path)
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = None
        data = data if isinstance(data, dict) else {}
        pid = data.get("pid") if type(data.get("pid")) is int and data.get("pid") > 0 else None
        owner = data.get("host") if isinstance(data.get("host"), str) else None
        started = data.get("started_at")
        started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else mtime
        if pid == os.getpid() and owner == host:
            continue
        if now - max(started, mtime) >= MIGRATION_LOCK_TTL:  # a long copy keeps the file fresh
            continue
        if pid and owner == host and os.name != "nt" and not _process_alive(pid):
            continue
        return {"pid": pid, "host": owner, "started_at": started, "path": path}
    return None


def migration_notice_params(lock: dict) -> dict:
    """The data_dir_migrating parameters for a lock: local start time and process id."""
    import time

    return {"started": time.strftime("%H:%M", time.localtime(lock.get("started_at") or 0)),
            "pid": str(lock.get("pid") or "?")}


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# The API listens on this address only, and clients spell it here and nowhere else
# (I30b). "localhost" lets the resolver choose, and Windows answers ::1 first: every
# call waited about 2s for that refusal (docs/atomic-install-design.md §8 item 32).
API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 8000

# The interface contract this code speaks (docs/shared-local-service-design.md 4.6): one
# integer, raised when a REST route, a hook report or an MCP tool's REST call changes in
# a way the other side of an older generation cannot handle. Every request through
# ``api_opener`` declares it in CONTRACT_HEADER, so hooks, MCP servers and the CLI of any
# installation tell the service which generation they are. A client may also name the
# lowest service generation it works with in CONTRACT_NEEDS_HEADER; without it, its own.
# The service refuses a client outside its window and says which side to update
# (aiteam.api.contract); a request without the header is served as before.
API_CONTRACT = 6
CONTRACT_HEADER = "X-AITeam-Contract"
CONTRACT_NEEDS_HEADER = "X-AITeam-Contract-Needs"
# The status of that refusal. Its body (aiteam.types.ContractMismatch) says
# error=contract_mismatch and carries the line to show the user.
CONTRACT_REFUSED_STATUS = 426


def contract_refusal(status: int, body: bytes | str) -> str | None:
    """The line to show the user when the service refused this client's interface
    contract (a CONTRACT_REFUSED_STATUS answer whose body says contract_mismatch);
    None for any other answer.

    A refusal is not an outage: the service answered, and answers the same until one
    side is updated. A client shows the line, and neither redelivers the request nor
    restarts the service over it. Every client asks this one function.
    """
    if status != CONTRACT_REFUSED_STATUS:
        return None
    try:
        answer = json.loads(body)
    except ValueError:
        return None
    if not isinstance(answer, dict) or answer.get("error") != "contract_mismatch":
        return None
    detail = answer.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail
    return "本机服务与本会话的安装接口不兼容，拒绝了这次请求。"


def api_port_file() -> Path:
    """The file the API writes its port to; raises ``DataDirMissing`` like ``os_data_dir``."""
    return os_data_dir() / "api_port.txt"


def api_url_for(port: int) -> str:
    """The base URL of the API on this machine at ``port``."""
    return f"http://{API_HOST}:{port}"


def _get_api_url() -> str:
    """Return current API URL. AITEAM_API_URL env var takes highest priority."""
    env_url = os.environ.get("AITEAM_API_URL")
    if env_url:
        return env_url
    try:
        port = int(api_port_file().read_text().strip())
    except (DataDirMissing, OSError, ValueError):
        port = DEFAULT_API_PORT
    return api_url_for(port)


def is_loopback_host(host: str | None) -> bool:
    """Whether ``host`` names this machine: 127.0.0.0/8, ::1 or localhost.

    Judged on the normalised name (lower case, no trailing dot, no IPv6 brackets), so
    "LOCALHOST.", "[::1]" and "127.0.0.10" are loopback and "localhost.example.com"
    is not. The API opener and the test suite's guard both ask this one function.
    """
    name = (host or "").lower().rstrip(".").removeprefix("[").removesuffix("]")
    if name == "localhost":
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


class _LoopbackDirectProxyHandler(urllib.request.ProxyHandler):
    """The environment's proxies, except for a loopback host, which is reached directly."""

    def proxy_open(self, req, proxy, kind):
        if is_loopback_host(urllib.parse.urlsplit(req.full_url).hostname):
            return None
        return super().proxy_open(req, proxy, kind)


def _windows_port_has_no_listener(port: int, deadline: float) -> bool:
    """Both Windows TCP listener tables must rule out the port within the request budget."""
    try:
        import ctypes
        import socket

        get_table = ctypes.WinDLL("iphlpapi.dll").GetExtendedTcpTable
        get_table.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
                              ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        get_table.restype = ctypes.c_uint32
        target = port.to_bytes(2, "big")
        # MIB_TCP[6]TABLE_OWNER_PID starts with a DWORD entry count. Each
        # MIB_TCP[6]ROW_OWNER_PID holds dwLocalPort in network byte order.
        for family, row_size, port_offset in ((socket.AF_INET, 24, 8), (socket.AF_INET6, 56, 20)):
            if time.monotonic() >= deadline:
                return False
            size = ctypes.c_uint32()
            # Table class 3 is TCP_TABLE_OWNER_PID_LISTENER.
            if get_table(None, ctypes.byref(size), False, family, 3, 0) != 122 or size.value < 4:
                return False  # ERROR_INSUFFICIENT_BUFFER is expected for the size query.
            if time.monotonic() >= deadline:
                return False
            table = ctypes.create_string_buffer(size.value)
            if get_table(table, ctypes.byref(size), False, family, 3, 0) != 0:
                return False
            count = int.from_bytes(table[:4], "little")
            if 4 + count * row_size > min(len(table), size.value):
                return False
            # Any listener on this port prevents a shortcut, including wildcard
            # or dual-stack sockets. Leave address selection to the HTTP client.
            start = 4 + port_offset
            offsets = range(start, start + count * row_size, row_size)
            if any(table[offset:offset + 2] == target for offset in offsets):
                return False
    except (AttributeError, ImportError, OSError):
        return False
    return time.monotonic() < deadline


class _WindowsLoopbackRefusal(urllib.request.BaseHandler):
    """Report a verified empty loopback port without waiting for Winsock to refuse."""

    def http_request(self, request):
        target = urllib.parse.urlsplit(request.full_url)
        timeout = request.timeout
        if not is_loopback_host(target.hostname) or not (
            isinstance(timeout, (float, int)) and timeout > 0
        ):
            return request
        try:
            port = target.port
        except ValueError:
            return request
        if port is None:
            port = 443 if target.scheme == "https" else 80
        if not port:
            return request
        deadline = time.monotonic() + timeout
        if _windows_port_has_no_listener(port, deadline):
            raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
        request.timeout = deadline - time.monotonic()
        if request.timeout <= 0:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return request

    https_request = http_request


def api_opener(*handlers, declare: bool = True) -> urllib.request.OpenerDirector:
    """A urllib opener for requests to the API, with ``handlers`` added.

    A loopback host is reached directly whatever HTTP_PROXY and NO_PROXY say, an
    explicit AITEAM_API_URL included (curl has done the same since 7.86): a proxy
    cannot reach this machine's loopback, or reaches it the long way with the request
    body in hand. NO_PROXY=localhost alone does not cover 127.0.0.1. Other hosts keep
    the environment's proxies.

    Every request it opens declares this code's interface contract (CONTRACT_HEADER),
    unless the request names one itself. With ``declare=False`` none is added: a request
    sent on behalf of a client from before contracts goes out as that client sent it.
    """
    if sys.platform == "win32":
        handlers = (*handlers, _WindowsLoopbackRefusal())
    opener = urllib.request.build_opener(_LoopbackDirectProxyHandler(), *handlers)
    if declare:
        opener.addheaders.append((CONTRACT_HEADER, str(API_CONTRACT)))
    return opener


_API_OPENER: urllib.request.OpenerDirector | None = None


def open_api(request: urllib.request.Request | str, timeout: float, *, declare: bool = True):
    """``urlopen`` for a request to the API, through ``api_opener`` (built once, like urlopen's;
    the rare undeclared request, ``declare=False``, through one of its own)."""
    global _API_OPENER
    if not declare:
        return api_opener(declare=False).open(request, timeout=timeout)
    if _API_OPENER is None:
        _API_OPENER = api_opener()
    return _API_OPENER.open(request, timeout=timeout)


MAX_FIELD_LEN = 500
MAX_PAYLOAD_BYTES = 32_768  # Overall payload limit 32KB; exceeding drops non-essential fields
# Raising it can void the connect_failed guarantee: see the size note in hook_delivery.py.
LARGE_FIELDS = {"last_assistant_message", "agent_transcript_path", "transcript_path"}
# Fields that must be preserved (not dropped even if payload exceeds limit)
ESSENTIAL_FIELDS = {
    "hook_event_name",
    "session_id",
    "tool_name",
    "tool_input",
    "cc_team_name",
    # 路径字段短（LARGE_FIELDS 已截 500 字符）且承载 wf_id 提取——超限剥离会
    # 让 SubagentStop 丢失 wf_id、per-run 建队/迁移失败（2026-07-07 D1 实录）
    "transcript_path",
    "agent_transcript_path",
    # cwd 同样短，且是**唯一**能反查主会话 transcript 的兜底键：
    # leader_usage.locate_main_transcript 在路径不可用时走 <slug(cwd)>/<session_id>.jsonl，
    # 而那条兜底的 docstring 写明兜的就是"超大载荷被剥离到必留字段"这一档——
    # cwd 不在必留里，兜底就在它专为之而生的场景里必然失效（2026-08-03 排查发现）。
    # 项目归属匹配（_resolve_project_id_by_cwd）也吃同一个键。
    "cwd",
    # PostCompact 的两个字段：压缩摘要动辄几万字，整体载荷必然超 32KB 闸，
    # 于是 trigger 与摘要长度双双被剥掉，落库成 {trigger:"", summary_chars:0}
    # ——生产实测就是这条形状。摘要正文本来就刻意不存，改为在 hook 侧算好长度
    # 再把正文扔掉（见 _trim_payload），长度与 trigger 一起进必留字段。
    "trigger",
    "compact_summary_chars",
    # Redelivery identity and subagent attribution; see send_event.py for why.
    "tool_use_id",
    "agent_id",
    "agent_type",
    # A tool failure's reason, interrupt flag and duration; see send_event.py for why.
    "error",
    "is_interrupt",
    "duration_ms",
}


def _trim_payload(payload: dict) -> dict:
    """Truncate oversized fields to prevent HTTP timeouts.

    Two-level protection:
    1. Known large fields truncated to MAX_FIELD_LEN (500 chars)
    2. If overall exceeds 50KB, all string fields truncated to 200 chars
    """
    trimmed = {}
    for k, v in payload.items():
        if k == "compact_summary":
            # Measure here and drop the body: the OS deliberately never stores the
            # summary text (it is back in the model's context after the compact),
            # so shipping tens of KB over HTTP only serves to trip the size gate
            # and lose the one number we actually wanted.
            trimmed["compact_summary_chars"] = len(v) if isinstance(v, str) else 0
            continue
        if k in LARGE_FIELDS:
            if isinstance(v, str) and len(v) > MAX_FIELD_LEN:
                trimmed[k] = v[:MAX_FIELD_LEN] + "...(truncated)"
            elif isinstance(v, dict):
                trimmed[k] = str(v)[:MAX_FIELD_LEN] + "...(truncated)"
            else:
                trimmed[k] = v
        elif k == "tool_response" and isinstance(v, dict):
            # Truncate tool output but preserve structure
            tr = {}
            for rk, rv in v.items():
                if isinstance(rv, str) and len(rv) > MAX_FIELD_LEN:
                    tr[rk] = rv[:MAX_FIELD_LEN] + "...(truncated)"
                else:
                    tr[rk] = rv
            trimmed[k] = tr
        else:
            trimmed[k] = v

    # Overall size check: if exceeds 50KB, truncate all string fields recursively
    payload_str = json.dumps(trimmed)
    if len(payload_str) > 50_000:
        for k, v in trimmed.items():
            if isinstance(v, str) and len(v) > 200:
                trimmed[k] = v[:200] + "...(truncated)"

    return trimmed


# The API refuses a body over this with 413 (aiteam/api/middleware.py _MAX_BODY_BYTES;
# tests/unit/hooks/test_hook_core_equivalence.py pins the two together). Stripping to
# ESSENTIAL_FIELDS does not bound a body: tool_input is essential and passes whole, so a
# large Write can still be refused - and then the start it closes stays "running".
MAX_BODY_BYTES = 2 * 1024 * 1024
FIT_MARGIN_BYTES = 4096    # a fitted body aims this far under the limit
HEAD_BYTES = 2048          # how much of a replaced field's serialized text its placeholder keeps
# Kept as they are when a body is fitted: the keys that pair an event with its start and
# attribute it, the failure's flags and reason, and the strip markers.
UNCUT_FIELDS = frozenset({
    "hook_event_name", "session_id", "tool_use_id", "tool_name", "agent_id", "agent_type",
    "cwd", "cc_team_name", "transcript_path", "agent_transcript_path", "trigger",
    "is_interrupt", "duration_ms", "error", "_stripped", "_original_size",
})
# What is sent when the kept fields alone are over the limit: enough to close the activity.
SKELETON_FIELDS = (
    "hook_event_name", "session_id", "tool_use_id", "tool_name", "agent_id", "agent_type",
    "is_interrupt", "duration_ms", "error", "_stripped", "_original_size",
)


def _replace_by_stub(holder: dict, key: object, text: str, size: int, now: int | None = None) -> int:
    """Put a placeholder for ``holder[key]`` (serialized as ``text``, ``now`` bytes at present)
    when that saves bytes; the body's new size."""
    stub = {"_truncated": True, "bytes": len(text), "head": text[:HEAD_BYTES]}
    saved = (len(text) if now is None else now) - len(json.dumps(stub))
    if saved <= 0:
        return size
    holder[key] = stub
    return size - saved


def _fit_body(body: dict, event_name: str) -> bytes | None:
    """``body`` serialized, fitted under MAX_BODY_BYTES; None when not even the skeleton fits.

    A body within the limit comes back byte for byte. ``body`` has been through
    _trim_payload, whose 50KB step already cut every top-level string to 200
    characters, so the bulk can only sit in a container. Fields outside UNCUT_FIELDS
    are taken largest first: inside a dict (tool_input, tool_response) the largest
    sub-fields are replaced by a placeholder ({"_truncated", "bytes", "head"}) and the
    small ones (file_path, command) stay; only when that is not enough does the whole
    field go. Each top-level and second-level field is serialized once and the total
    is kept by subtracting what each placeholder saves, until the body is
    FIT_MARGIN_BYTES under the limit. If the kept fields alone are over it, the
    SKELETON_FIELDS are sent instead, so the activity can still be closed.
    """
    data = json.dumps(body).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        return data
    sys.stderr.write(
        f"[aiteam-hook] {event_name}: body over the API limit "
        f"({len(data)} bytes > {MAX_BODY_BYTES}), largest fields cut\n"
    )
    target = MAX_BODY_BYTES - FIT_MARGIN_BYTES
    fitted, size = dict(body), len(data)
    texts = {key: json.dumps(value) for key, value in fitted.items() if key not in UNCUT_FIELDS}
    for key in sorted(texts, key=lambda k: len(texts[k]), reverse=True):
        if size <= target:
            break
        if isinstance(fitted[key], dict):
            inner, before = dict(fitted[key]), size
            subtexts = {sub: json.dumps(value) for sub, value in inner.items()}
            for sub in sorted(subtexts, key=lambda k: len(subtexts[k]), reverse=True):
                if size <= target:
                    break
                size = _replace_by_stub(inner, sub, subtexts[sub], size)
            fitted[key] = inner
            if size > target:
                size = _replace_by_stub(fitted, key, texts[key], size, len(texts[key]) - (before - size))
        else:
            size = _replace_by_stub(fitted, key, texts[key], size)
    data = json.dumps(fitted).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        return data
    data = json.dumps({key: fitted[key] for key in SKELETON_FIELDS if key in fitted}).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        sys.stderr.write(f"[aiteam-hook] {event_name}: the kept fields alone are over the limit, skeleton sent\n")
        return data
    sys.stderr.write(f"[aiteam-hook] {event_name}: even the skeleton is over the limit, event dropped\n")
    return None


class HookPostState(StrEnum):
    """Outcome of one hook invocation, from the entry script's point of view.

    Five states, only three of which ``post_event`` can return; ``INVOKED`` and
    ``INERT_DROPPED`` describe what happened *before* the POST and are reported by
    the entry script itself. They live here so every harness names the same
    outcomes. The finer reason for a failed POST is the failure class that
    ``post_event_detailed`` returns alongside the state.
    """

    INVOKED = "invoked"                    # entry script ran, before any decision
    INERT_DROPPED = "inert_dropped"        # dropped by the harness inert-tool guard
    POSTED = "posted"                      # API accepted the event
    POST_UNREACHABLE = "post_unreachable"  # any URLError, HTTP error statuses included
    ERROR = "error"                        # anything else (encode, read timeout, ...)


def classify_post_failure(exc: BaseException) -> tuple[str, int | None]:
    """Sort a failed hook POST into one of the failure classes, with its HTTP status.

    Order matters: HTTPError is a subclass of URLError, and urllib wraps only the
    connect-and-send phase in URLError. Exceptions raised while waiting for the
    response (a read timeout, a dropped connection) come through unwrapped.
    """
    if isinstance(exc, urllib.error.HTTPError):
        if 400 <= exc.code < 500:
            return "http_4xx", exc.code
        if 500 <= exc.code < 600:
            return "http_5xx", exc.code
        return "other", exc.code
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, ConnectionRefusedError):
            return "refused", None
        return "connect_failed", None
    if isinstance(exc, TimeoutError):
        return "timeout_after_send", None
    if isinstance(exc, (ConnectionError, http.client.HTTPException)):
        return "reset_after_send", None
    return "other", None


def post_event(
    payload: dict, api_url: str, *, extra_essential_fields: frozenset[str] = frozenset(),
) -> HookPostState:
    """Serialize, size-guard and POST one hook payload. Never raises.

    The state half of ``post_event_detailed``; the return values and stderr
    lines are unchanged from before the failure classes existed, because the
    Codex entry derives its reason codes from those stderr suffixes.
    """
    return post_event_detailed(
        payload, api_url, extra_essential_fields=extra_essential_fields,
    )[0]


def post_event_detailed(
    payload: dict, api_url: str, *, extra_essential_fields: frozenset[str] = frozenset(),
) -> tuple[HookPostState, str]:
    """``post_event`` plus the failure class: ("posted" or one of the classes of
    ``classify_post_failure``). Never raises.

    By default, the same request body as ``send_event.py`` main(): the
    oversize path keeps only ESSENTIAL_FIELDS and appends ``_stripped`` /
    ``_original_size`` in that order. Failures are written to stderr and nothing
    else - a hook must never block or slow down its host.

    The stderr label comes from the payload's ``hook_event_name`` rather than
    ``sys.argv[1]``; every entry script sets that key before calling in, and the
    request body (the thing under test) is unaffected either way.
    A harness may explicitly retain its own metadata without changing the defaults.
    """
    event_name = payload.get("hook_event_name") or "unknown"
    try:
        data = json.dumps(payload).encode("utf-8")
        if len(data) > MAX_PAYLOAD_BYTES:
            preserved = ESSENTIAL_FIELDS | extra_essential_fields
            stripped = {k: v for k, v in payload.items() if k in preserved}
            stripped["_stripped"] = True
            stripped["_original_size"] = len(data)
            sys.stderr.write(
                f"[aiteam-hook] {event_name}: payload too large "
                f"({len(data)} bytes > {MAX_PAYLOAD_BYTES}), stripped to essentials\n"
            )
            data = _fit_body(stripped, event_name)
            if data is None:
                return HookPostState.ERROR, "too_large"
        req = urllib.request.Request(
            f"{api_url}/api/hooks/event",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with open_api(req, 1.5) as resp:
            resp.read()  # Consume response without output - decisions handled by workflow_reminder.py
        return HookPostState.POSTED, "posted"

    except urllib.error.URLError as e:
        # OS service not running; output to stderr for debugging (doesn't block the host)
        sys.stderr.write(f"[aiteam-hook] {event_name}: API unreachable - {e}\n")
        return HookPostState.POST_UNREACHABLE, classify_post_failure(e)[0]
    except Exception as e:
        # Log other errors to stderr as well
        sys.stderr.write(f"[aiteam-hook] {event_name}: error - {e}\n")
        return HookPostState.ERROR, classify_post_failure(e)[0]


def _sanitize_inline(text: str) -> str:
    """Flatten quoted text into one safe line before it is injected.

    Collapsing whitespace is not enough: ``str.split()`` only knows whitespace, so
    Unicode format characters (Cf) and most control characters (Cc) pass through,
    and they are the ones that matter. U+202E makes the shown text read reversed,
    U+200B hides content between two visible characters. None of them has a
    legitimate use in a one-line hint; their only effect is that what a reader
    sees differs from what is there. Replace the whole C category with spaces,
    then collapse. The one exception is an unassigned code point in the emoji and
    symbol blocks: newer Unicode versions keep adding pictographs there, and this
    Python's Unicode data reads them as unassigned (aiteam.text_safety.clean_text
    keeps the same table; a parity test holds the two equal).
    """
    cleaned = "".join(" " if _unsafe_char(char) else char for char in (text or ""))
    return " ".join(cleaned.split())


_SYMBOL_BLOCKS = ((0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FBFF))


def _unsafe_char(char: str) -> bool:
    kind = unicodedata.category(char)
    if kind[0] != "C":
        return False
    return kind != "Cn" or not any(low <= ord(char) <= high for low, high in _SYMBOL_BLOCKS)


# ---------------------------------------------------------------------------
# Direction memories (memory v2): the one fetch and render behind every injection
# ---------------------------------------------------------------------------

# Kind labels; the API already orders entries by kind priority (constraint first).
MEMORY_KIND_LABELS = {
    "constraint": "约束/护栏",
    "design": "设计意图",
    "directive": "工作方式",
    "preference": "格式偏好",
}

# 方向记忆注入保险丝（记忆 v2.1，2026-07-31）：3000 字方向层总配额加格式开销。
# 语义是保险丝不是预算：服务端写入侧已按桶字符配额（1200+1500+300=3000）卡死存储量，
# 正常情况下这里永远不会触发截断。它只兜一种异常：有人绕过 API 直改库把方向层撑爆，
# 注入不至于淹没简报或子 agent 的其余上下文。只计条目行（每条比正文多约 10 字的前缀
# 与标签），标题不计：满配额分在 40 条以内时全数送达，三个注入入口同一口径。
# 旧值 900 是常态截断线：存储红线允许 16,000 字，注入只给 900，实测 48 条里只有头
# 2 到 3 条真到得了会话手上。
MEMORY_INJECT_FUSE = 3400

# The tail line once the fuse cut entries off; ``{count}`` is how many.
MEMORY_OVERFLOW = "…另有 {count} 条见 memory_list（按 kind 优先级已截断）"

# An unknown kind is quoted text: cleaned, and capped like any other quoted field.
_MEMORY_LABEL_CHARS = 200


def fetch_direction_memories(api_url: str, *, project_id: str = "", project_dir: str = "",
                             timeout: float = 2.0) -> tuple[list | None, BaseException | None]:
    """The valid direction-layer entries in the API's order, and why there are none if so.

    ``(items, None)`` when the API answered with a list; ``(None, error)`` otherwise,
    the error as raised (an answer without the list is a ValueError), so the caller
    tells "not fetched this time" from "now empty". ``project_id`` reads that
    project's bucket. Otherwise ``project_dir`` (a cwd) lets the API resolve it: the
    directory's own fingerprint bucket (dir:<sha1>) for an unregistered one, so a
    session inherits global and user entries plus its own and never another
    project's (the 2026-07-21 cross-project leak). The fingerprint is derived in the
    API alone; a hook only passes the path.
    """
    try:
        request = urllib.request.Request(f"{api_url}/api/memories", method="GET")
        if project_id:
            request.add_header("X-Project-Id", project_id)
        elif project_dir:
            request.add_header("X-Project-Dir", urllib.parse.quote(project_dir, safe="/:.-_\\"))
        with open_api(request, timeout) as response:
            document = json.loads(response.read().decode("utf-8"))
        items = document.get("data") if isinstance(document, dict) else None
        if not isinstance(items, list):
            raise ValueError("the memories answer carries no list")
        return items, None
    except Exception as exc:
        return None, exc


def render_direction_memories(items: list, *, header: str, bullet: str = "  ",
                              overflow: str = MEMORY_OVERFLOW, budget: int = MEMORY_INJECT_FUSE) -> list:
    """The section's lines (header, one line per entry, a blank line); [] for no entries.

    Only past ``budget`` characters of entry lines are entries cut, in the API's
    priority order, with one ``overflow`` line saying how many; normally never.
    Every entry's text goes through the shared cleaner.
    """
    lines = []
    used = 0
    cut = 0
    for item in items if isinstance(items, list) else []:
        if cut:
            cut += 1
            continue
        content = _sanitize_inline(item.get("content") or "") if isinstance(item, dict) else ""
        if not content:
            continue
        kind = str(item.get("kind") or "preference")
        label = MEMORY_KIND_LABELS.get(kind) or _sanitize_inline(kind)[:_MEMORY_LABEL_CHARS]
        entry = f"{bullet}[{label}] {content}"
        if used + len(entry) > budget:
            cut = 1
            continue
        lines.append(entry)
        used += len(entry)
    if cut:
        lines.append(bullet + overflow.format(count=cut))
    return [header, *lines, ""] if lines else []


def render_memory_resend(lines: list | None, *, header: str, changed: bool) -> list:
    """A memory section sent again into a context: the one it lacks, or the one that changed since.

    Whole, never a line diff (a model patching its own copy can end up working to a
    stale rule), under a title with the millisecond UTC time, so the host never
    drops it as an earlier copy's text. A section with no entries now says so.
    """
    import time

    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"
    title = (f"[AI Team OS] 方向记忆自上次注入后有变化，以这一份为准（{stamp}）：" if changed
             else f"[AI Team OS] 补上此前没送到的方向记忆（{stamp}）：")
    return [title, *(lines or [header, "  （当前没有有效条目）", ""])]


class InvocationAudit:
    """Keep only allowlisted metadata; audit failure must never affect the hook.

    The log rotates inline, with no timer: a write that finds the file at
    ``max_bytes`` renames it to ``<name>.1`` (replacing the previous one) and
    starts a new file, so each host keeps at most about twice ``max_bytes``.
    Writers coordinate on the open file's advisory lock and recheck its inode;
    contention costs at most 50 ms before this best-effort audit is skipped.
    Imports stay inside the methods: every PreToolUse hook loads this module,
    only the unread entries build an audit.
    """

    max_bytes = 5 * 1024 * 1024
    lock_wait_seconds = 0.05

    def __init__(self, *, host: str) -> None:
        import threading
        import time
        import uuid

        if host not in {"cc", "codex"}:
            raise ValueError("unsupported audit host")
        self.host = host
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.metadata = {
            "call_id": uuid.uuid4().hex, "stage": "startup", "reader": None,
            "pid": os.getpid(), "ppid": os.getppid(),
            "resolved_project_id": None, "cwd_provided": False, "cwd_hash": None,
        }

    def update(self, **values: object) -> None:
        with self.lock:
            self.metadata.update(values)

    def record(self, event: str, reason: str, output_chars: int = 0) -> None:
        try:
            import time
            from datetime import UTC, datetime
            from pathlib import Path

            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            path = Path(os.environ.get("AITEAM_UNREAD_AUDIT_PATH") or (
                state / "ai-team-os" / self.host / "unread-invocations.jsonl"
            ))
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.lock:
                record = {**self.metadata, "event": event, "reason": reason,
                          "timestamp": datetime.now(UTC).isoformat(),
                          "elapsed_ms": round((time.monotonic() - self.started) * 1000, 3),
                          "output_chars": output_chars}
            line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
            self._append(path, line)
        except Exception:
            pass

    def _append(self, path, line: bytes) -> None:
        import fcntl
        import stat
        import time

        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        deadline = time.monotonic() + self.lock_wait_seconds
        while time.monotonic() < deadline:
            fd = os.open(path, flags, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(min(0.001, max(0, deadline - time.monotonic())))
                    continue
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    return
                # Every writer locks, then checks that it still owns the current
                # pathname. A descriptor opened before another writer's rotation
                # must be reopened rather than appended to the archived inode.
                try:
                    current = os.stat(path, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    continue
                os.fchmod(fd, 0o600)
                if info.st_size >= self.max_bytes:
                    os.replace(path, path.with_name(path.name + ".1"))
                    continue
                # One append write preserves line boundaries across hook processes.
                os.write(fd, line)
                return
            finally:
                os.close(fd)


# ---------------------------------------------------------------------------
# Context watermark (docs/agent-reuse-watermark-design.md §5)
#
# How full a sub-agent's context is, read from its transcript. Hooks cannot
# import aiteam, so this is the single implementation: aiteam.api.workflow_ingest
# and aiteam.api.agent_context import it from here.
# ---------------------------------------------------------------------------

# Tail window of a transcript: read the last 64KB first; when no assistant line
# with usage is in it, extend backwards block by block (each twice the last)
# until the cap. A single line is not always far below 64KB: wf-a7bf3e2641 ends
# in a 66,188-byte attachment after a 67,078-byte assistant line, both outside a
# 64KB window, so its watermark went unread (09-30 forensics). The 4MB cap covers
# MB-sized tool results without reading a whole large transcript.
CTX_TAIL_BYTES = 65536
CTX_TAIL_MAX_BYTES = 4 * 1024 * 1024

# Reuse advice is cut at two absolute context sizes (maintainer's ruling 11-29):
# below CTX_REUSE_MAX_TOKENS an agent takes any follow-up; from there up to
# CTX_HANDOFF_TOKENS small jobs only (one local change, a question); at or above
# CTX_HANDOFF_TOKENS its work is handed over to a fresh agent. These are the only
# spellings of the numbers: hooks and aiteam.api.agent_reuse read them here, and
# memories, skills and templates do not repeat them.
CTX_REUSE_MAX_TOKENS = 400_000
CTX_HANDOFF_TOKENS = 600_000

TIER_REUSE = "reuse"
TIER_SMALL_ONLY = "small_only"
TIER_HANDOFF = "handoff"

# The tier text, in the two languages user lines come in (user_notice picks one;
# model lines are Chinese). Per language: the band each tier names ({reuse} and
# {handoff} are the thresholds as sizes), and per tier the advice every reader
# gets with a gloss that only the full form adds. Mind the 160 columns a user
# line has (tests/unit/hooks/test_agent_watermark.py pins the widest).
_TIER_BAND = {
    "zh": {TIER_REUSE: "低于 {reuse}", TIER_SMALL_ONLY: "{reuse}到 {handoff}", TIER_HANDOFF: "{handoff}及以上"},
    "en": {TIER_REUSE: "below {reuse}", TIER_SMALL_ONLY: "{reuse} to {handoff}", TIER_HANDOFF: "{handoff} and above"},
}
_TIER_ADVICE = {
    "zh": {
        TIER_REUSE: ("可直接续用", ""),
        TIER_SMALL_ONLY: ("只派小活，大活新开 agent", "小活指单处修改、回答问题"),
        TIER_HANDOFF: ("不再续派，先让它写交接 memo，再新开 agent 承接", ""),
    },
    "en": {
        TIER_REUSE: ("fine to reuse", ""),
        TIER_SMALL_ONLY: ("small jobs only, big ones to a new agent", "a small job is one local change or a question"),
        TIER_HANDOFF: ("do not reuse; have it write a handoff memo, then start a new agent", ""),
    },
}
# '<size> token（<band>）：<advice>', and the advice with its gloss.
_ADVICE_FORM = {"zh": ("{size} token（{band}）：{advice}", "{advice}（{gloss}）"),
                "en": ("{size} tokens ({band}): {advice}", "{advice} ({gloss})")}


def watermark_tier(tokens: int) -> str:
    """The reuse tier of a context size: TIER_REUSE, TIER_SMALL_ONLY or TIER_HANDOFF."""
    if tokens < CTX_REUSE_MAX_TOKENS:
        return TIER_REUSE
    if tokens < CTX_HANDOFF_TOKENS:
        return TIER_SMALL_ONLY
    return TIER_HANDOFF


def wan(tokens: int) -> str:
    """A token count in units of 10,000 (万), cut (not rounded) to one decimal, which is dropped when zero.

    Cutting keeps a size on the side of the band it is in: 399,999 reads 39.9 万,
    never "40 万（低于 40 万）". 169,000 -> '16.9 万', 400,000 -> '40 万'.
    """
    tenths = max(0, int(tokens)) // 1_000
    return f"{tenths // 10} 万" if tenths % 10 == 0 else f"{tenths // 10}.{tenths % 10} 万"


def kilo(tokens: int) -> str:
    """A token count in thousands, cut like ``wan`` (same 1,000-token step): 399,999 -> '399k'."""
    return f"{max(0, int(tokens)) // 1_000}k"


_SIZE = {"zh": wan, "en": kilo}


def watermark_advice(tokens: int, *, brief: bool = False, language: str = "zh") -> str:
    """'<size> token（<band>）：<advice>（<gloss>）' for a context size; ``brief`` leaves the gloss out.

    e.g. '52.3 万 token（40 万到 60 万）：只派小活，大活新开 agent（小活指单处修改、回答问题）',
    or with language="en" '523k tokens (400k to 600k): small jobs only, big ones to a new agent (...)'.
    The model reads the full Chinese form; a user line is the brief one in the user's language.
    """
    tier = watermark_tier(tokens)
    size = _SIZE[language]
    band = _TIER_BAND[language][tier].format(reuse=size(CTX_REUSE_MAX_TOKENS), handoff=size(CTX_HANDOFF_TOKENS))
    advice, gloss = _TIER_ADVICE[language][tier]
    whole, glossed = _ADVICE_FORM[language]
    if gloss and not brief:
        advice = glossed.format(advice=advice, gloss=gloss)
    return whole.format(size=size(tokens), band=band, advice=advice)


def _usage_int(value: object) -> int:
    """str/int/float/None (snapshot numbers are often strings) to int; 0 when it does not convert."""
    try:
        if value is None or value == "":
            return 0
        return int(float(value))
    except (ValueError, TypeError):
        return 0


def usage_ctx_tokens(usage: dict) -> int:
    """The D1-ruled measure of one API usage block: input + cache_creation_input + cache_read_input + output.

    Reconciled against the per-agent tokens of a finished wf_<id>.json (equal for
    error agents, 3~12% high for done ones) and equal to the harness's own
    ``subagent_tokens``. Summing across turns was rejected (cache_read counted
    again each turn, ~445x).
    """
    return (
        _usage_int(usage.get("input_tokens"))
        + _usage_int(usage.get("cache_creation_input_tokens"))
        + _usage_int(usage.get("cache_read_input_tokens"))
        + _usage_int(usage.get("output_tokens"))
    )


def _assistant_usage(raw: bytes) -> tuple[str, int] | None:
    """One jsonl line -> (message id, lastCtx) when it is an assistant line carrying message.usage."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001 - a damaged line is skipped
        return None
    if not isinstance(obj, dict) or obj.get("type") != "assistant":
        return None
    msg = obj.get("message")
    usage = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(usage, dict):
        return None
    return str(msg.get("id") or ""), usage_ctx_tokens(usage)


def _tail_lines(path: Path):
    """The lines of ``path`` from the end backwards, within the tail window; OSError propagates.

    Reads ``CTX_TAIL_BYTES`` from the end first, then extends backwards block by
    block (each twice the last) up to ``CTX_TAIL_MAX_BYTES`` in total. The head of
    a block may be half a line; it is kept and joined with the next block, never
    yielded alone, so a line cut by the cap is not yielded at all.
    """
    with path.open("rb") as f:
        end = f.seek(0, os.SEEK_END)
        block = CTX_TAIL_BYTES
        read = 0
        carry = b""  # head of the previous block: a line whose start is further back
        while end > 0 and read < CTX_TAIL_MAX_BYTES:
            start = max(0, end - min(block, CTX_TAIL_MAX_BYTES - read))
            f.seek(start)
            lines = (f.read(end - start) + carry).split(b"\n")
            read += end - start
            carry = lines.pop(0) if start > 0 else b""
            yield from reversed(lines)
            end = start
            block *= 2


def recent_assistant_ctx_tokens(path: Path, count: int) -> list[int]:
    """lastCtx of the last ``count`` assistant messages of an agent jsonl, newest first.

    One message written as several rows (one per content block) shares its id and
    usage and counts once. Fewer than ``count`` when the tail window holds fewer;
    empty when the read fails.
    """
    found: list[int] = []
    last_id = None
    try:
        for raw in _tail_lines(path):
            row = _assistant_usage(raw)
            if row is None or (row[0] and row[0] == last_id):
                continue
            last_id = row[0]
            found.append(row[1])
            if len(found) >= count:
                break
    except OSError:
        return []
    return found


def last_assistant_ctx_tokens(path: Path) -> int | None:
    """lastCtx of the last assistant line with message.usage in an agent jsonl.

    None when no assistant usage is within the tail window or the read fails
    (callers keep the old value).
    """
    recent = recent_assistant_ctx_tokens(path, 1)
    return recent[0] if recent else None


# ---------------------------------------------------------------------------
# Process exit
#
# On CPython 3.12 a daemon thread that takes the GIL back while the interpreter
# tears down can read its own thread state after Py_FinalizeEx has freed it: the
# process dies of SIGSEGV after the hook has answered, and macOS shows "Python
# quit unexpectedly". So no thread may be alive when the teardown starts. A
# thread that can always be stood down is joined at exit (workflow_reminder's
# watchdog, which hit this: it is set free as the guards answer). A fetch past
# its deadline cannot be, as it may stay blocked in a read: a hook with one ends
# through run_and_exit, with no teardown to race
# (tests/manual/tools_hook_exit_race.py).
# ---------------------------------------------------------------------------


def run_and_exit(entry: Callable[[], object]) -> NoReturn:
    """Run a hook script's entry, flush stdout and stderr, and end the process at once (os._exit).

    The exit status is the one the interpreter would have given: SystemExit's
    code (None 0, an int as is, anything else written to stderr and 1), 1 after
    the traceback of an uncaught exception, 120 when a flush fails.
    KeyboardInterrupt is left to the interpreter.
    """
    try:
        entry()
        status = 0
    except SystemExit as stop:
        status = _exit_status(stop.code)
    except Exception:
        sys.excepthook(*sys.exc_info())
        status = 1
    os._exit(status if _flushed(sys.stdout, sys.stderr) else 120)


def _exit_status(code: object) -> int:
    """The status the interpreter ends with for SystemExit(code)."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    sys.stderr.write(f"{code}\n")
    return 1


def _flushed(*streams) -> bool:
    """Flush each open stream; False when a flush fails."""
    ok = True
    for stream in streams:
        if stream is None or getattr(stream, "closed", False):
            continue
        try:
            stream.flush()
        except Exception:
            ok = False
    return ok
