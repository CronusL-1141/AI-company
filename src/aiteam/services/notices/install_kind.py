"""How OS was installed for a host, and where its baseline files live.

The answer picks the update command users see (E09) and, later, the baseline
installed copies are compared against. It is decided here, from files, and not
by the hook: a plugin user's session is usually served by the main-chain copy
under ``<config folder>/hooks/ai-team-os/``, which has no ``CLAUDE_PLUGIN_ROOT``,
so a hook-side guess always said "source install".

Rules (docs/user-notice-design.md E09, docs/config-dir-compat-design.md §4.3),
all within the relevant host's configuration folder:

* host ``codex``: a validated package adapter receipt identifies a desktop
  install; a source receipt identifies a source install. Without either the
  installation origin is unknown;
* host ``cc``: a package chain owner identifies a desktop install; otherwise
  ``installed_plugins.json`` lists ``ai-team-os@<marketplace>`` and
  settings ``enabledPlugins`` does not switch that key off -> ``cc-plugin``;
  otherwise the main chain's owner (``aiteam.paths.main_chain_owner``: the
  ``.chain-owner.json`` record, or for a chain installed before owner records
  the older machine-wide rule) is ``source`` -> ``cc-source``, its baseline from
  the record, else ``<OS data dir>/install_path.txt``; anything else (``plugin``
  with the plugin gone, or nothing recorded) -> ``unknown``.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from aiteam.paths import (
    CHAIN_OWNER_FILE,
    cc_config_dir,
    cc_main_chain_dir,
    chain_owner,
    codex_home,
    main_chain_owner,
    os_data_dir,
)
from aiteam.services import codex_receipt, managed_paths
from aiteam.storage.channel_identities import ChannelIdentityStore

PLUGIN_KEY_PREFIX = "ai-team-os@"
CODEX_OBSERVER_DIRNAME = "ai-team-os-observer"
CODEX_RECEIPT_NAME = ".aiteam-codex-install.json"
_MAX_JSON_BYTES = 1024 * 1024


@dataclass(frozen=True)
class InstallKind:
    """Installation kind plus the folder its files come from (when known)."""

    kind: str
    baseline: str = ""
    version: str = ""

    @property
    def variant(self) -> str:
        """Catalog variant name for E09."""
        return {
            "cc-plugin": "cc_plugin", "cc-source": "cc_source", "cc-package": "cc_package",
            "codex": "codex", "codex-package": "codex_package", "codex-unknown": "codex_unknown",
        }.get(self.kind, "unknown")

    @property
    def host(self) -> str:
        return "codex" if self.kind.startswith("codex") else "cc"


# Re-exported from aiteam.paths (one resolver, docs/config-dir-compat-design.md §5.1).
# os_data_dir raises DataDirMissing, a FileNotFoundError, when there is none.
__all__ = ["InstallKind", "cc_config_dir", "detect", "detect_for_session", "detect_sync", "os_data_dir"]


def _read_json(path: Path) -> dict:
    try:
        if path.stat().st_size > _MAX_JSON_BYTES:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _plugin_entry(config: Path) -> tuple[str, dict] | None:
    plugins = _read_json(config / "plugins" / "installed_plugins.json").get("plugins")
    if not isinstance(plugins, dict):
        return None
    for key, value in plugins.items():
        if isinstance(key, str) and key.startswith(PLUGIN_KEY_PREFIX):
            entries = value if isinstance(value, list) else [value]
            first = next((item for item in entries if isinstance(item, dict)), {})
            return key, first
    return None


def _plugin_switched_off(config: Path, key: str) -> bool:
    enabled = _read_json(config / "settings.json").get("enabledPlugins")
    return isinstance(enabled, dict) and enabled.get(key) is False


def _version_text(value: object) -> str:
    return value.strip().lstrip("v") if isinstance(value, str) else ""


def _codex_install(home: Path | None) -> InstallKind:
    unknown = InstallKind("codex-unknown")
    try:
        root = home if home is not None else codex_home()
        path = root / "hooks" / CODEX_OBSERVER_DIRNAME / CODEX_RECEIPT_NAME
        seen = managed_paths.inspect(root, path, limit=codex_receipt.MAX_BYTES, follow=True)
        if not seen.data:
            return unknown
        receipt = json.loads(seen.data.decode("utf-8"))
    except (OSError, RuntimeError, ValueError):
        return unknown
    if not isinstance(receipt, dict) or receipt.get("schema") != 1:
        return unknown

    version = _version_text(receipt.get("aiteam_version"))
    provider = receipt.get("provider", "source")
    # Package adapters only write regular receipts below the selected physical home.
    if provider == "package" and seen.kind == "file" and not codex_receipt.problem(receipt):
        return InstallKind("codex-package", baseline=receipt["program_root"], version=version)
    if provider == "source" and (version or not codex_receipt.problem(receipt)):
        # Source adapters used this version field before all ownership fields were populated.
        return InstallKind("codex", version=version)
    return unknown


def detect_sync(host: str) -> InstallKind:
    """Blocking detection; call through :func:`detect` from async code."""
    if host == "codex":
        return _codex_install(None)
    config = cc_config_dir()
    owner = chain_owner() or {}
    if owner.get("installed_by") == "package":
        baseline = owner.get("baseline")
        if (not isinstance(baseline, str) or "\0" in baseline or not Path(baseline).is_absolute()
                or managed_paths.inspect(config, cc_main_chain_dir() / CHAIN_OWNER_FILE, limit=_MAX_JSON_BYTES).link):
            return InstallKind("unknown")
        return InstallKind("cc-package", baseline=baseline, version=_version_text(owner.get("version")))
    plugin = _plugin_entry(config)
    if plugin is not None and not _plugin_switched_off(config, plugin[0]):
        entry = plugin[1]
        return InstallKind(
            "cc-plugin",
            baseline=str(entry.get("installPath") or ""),
            version=_version_text(entry.get("version")),
        )
    owner = main_chain_owner()
    if owner.get("installed_by") != "source":
        return InstallKind("unknown")
    return InstallKind("cc-source", baseline=str(owner.get("baseline") or "") or _recorded_source() or "")


def _recorded_source() -> str | None:
    """The checkout install.py recorded in the data directory (install_path.txt); None without one.

    Only where the source tree is: who owns the chain is ``main_chain_owner``'s answer.
    """
    try:
        return (os_data_dir() / "install_path.txt").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


async def detect(host: str) -> InstallKind:
    """Installation kind for ``host`` (file reads run in a worker thread)."""
    return await asyncio.to_thread(detect_sync, host)


async def detect_for_session(
    host: str, session_id: str, db_url: str, *, request_home: Path | None = None,
) -> InstallKind:
    """Prefer the current hook's verified home to an older session observation."""
    if host != "codex" or not session_id:
        return await detect(host)
    home = request_home if request_home is not None else await ChannelIdentityStore(db_url).codex_home_dir(session_id)
    if home is None or not home.is_absolute() or "\0" in str(home) or ".." in home.parts:
        # The hook event carrying the home may not have arrived before the notice fetch.
        return InstallKind("codex-unknown")
    return await asyncio.to_thread(_codex_install, home)
