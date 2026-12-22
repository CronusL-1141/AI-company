"""E41: Claude Code posts tool events to the service itself; this says why they do not arrive.

Nothing else would: Claude Code lets the tool go on, and the session looks normal while
its tool calls go unrecorded. What decides it is in the session's settings files, its
registration and the install record. The judgement is ``aiteam.hooks.http_hooks``, which
the installer uses too.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from aiteam import paths
from aiteam.hooks import hook_core, http_hooks
from aiteam.services.notices import install_scope
from aiteam.services.notices.detectors import DetectContext, Finding, Scope
from aiteam.services.notices.detectors.registration import dir_scope

CATALOG_ID = "tool_events_blocked"


def _registered(config: Path) -> set[str]:
    """Where this config folder's sessions post: its settings.json, or an enabled plugin's own hooks."""
    plugins = [Path(root) / "hooks" / "hooks.json"
               for roots in hook_core.enabled_plugin_installs(config).values() for root in roots]
    return set().union(*(http_hooks.registered_urls(http_hooks.read_settings(path))
                         for path in (config / "settings.json", *plugins)))


def _left_out(config: Path) -> tuple[str, dict[str, str]]:
    """Nothing is registered: whether the install left it out because Claude Code had no http hooks."""
    folder = config.resolve()  # the desktop app records the resolved one
    record = next((record for record in reversed(paths.install_records())
                   if record.get("host") == "cc" and Path(str(record.get("config_dir"))).resolve() == folder), {})
    version = record.get("cc_version")
    if not isinstance(version, str):
        return "", {}
    settings = http_hooks.read_settings(config / "settings.json")
    return http_hooks.left_out(settings, version, str(record.get("kind"))), {"version": version}


def _why(db_url: str, directory: str) -> tuple[str, dict[str, str]]:
    """(why this session's tool events do not arrive, or "" when they do; the line's parameters). Blocking."""
    config = paths.cc_config_dir()
    urls = _registered(config)
    if not urls:
        return _left_out(config)
    _database, own = install_scope.service_target(db_url)
    if own and urlsplit(own).port not in {urlsplit(url).port for url in urls}:
        return http_hooks.REASON_ADDRESS, {}
    layers = http_hooks.settings_layers(config, Path(directory) if directory else None)
    return next(filter(None, (http_hooks.blocked_by(layers, url) for url in urls)), ""), {}


class ToolEventsDetector:
    """One line per session while Claude Code cannot hand its tool events to this service."""

    name = "tool_events"
    catalog_ids = (CATALOG_ID,)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return self._prefix(ctx) is not None

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=(self._prefix(ctx) or CATALOG_ID,))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        directory = install_scope.project_directory(ctx)
        reason, params = await asyncio.to_thread(_why, ctx.repo.db_url, directory)
        if not reason:
            return []
        return [Finding(CATALOG_ID, f"{self._prefix(ctx)}{reason}", params, variant=reason, host="cc",
                        project_id=dir_scope(directory) if directory else "")]

    @staticmethod
    def _prefix(ctx: DetectContext) -> str | None:
        """Settings can differ per project folder, so each folder has its own finding."""
        return (install_scope.project_prefix(CATALOG_ID, ctx.host, install_scope.project_directory(ctx))
                or install_scope.key_prefix(CATALOG_ID, ctx.host))
