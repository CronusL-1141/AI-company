"""E14: a newer installation or changed Python sources awaiting a restart."""

from __future__ import annotations

import asyncio
import os
import time

import aiteam
from aiteam.runtime import registry, restart, source_snapshot, upgrade
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope
from aiteam.services.notices.install_scope import database_path


def _pending_upgrade(db_url: str, deadline: float) -> list[Finding]:
    if registry.runtime_manager() != "on_demand":
        return []
    database = database_path(db_url)
    if not database:
        return []
    registered = registry.load(database)
    if not registered:
        raise NoDataError
    if registered.pid != os.getpid():
        return []
    running = aiteam.__version__
    live = registered.model_copy(update={"version": running})
    disk = upgrade.pending_version(live, registered)
    if disk is None:
        raise NoDataError
    if not disk:
        return []
    count = restart.busy_in_database(database, deadline)
    if count is None:
        raise NoDataError
    return [Finding(
        catalog_id="api_version_stale", key=f"api_version_stale:{running}:{disk}",
        variant="busy" if count else "", params={"old": f"v{running}", "ver": f"v{disk}", "n": count},
    )]


def _find(db_url: str, deadline: float) -> list[Finding]:
    # A verified version upgrade has more specific instructions. A source
    # checkout can change without a version bump or an installer handoff.
    try:
        pending = _pending_upgrade(db_url, deadline)
    except NoDataError:
        if not source_snapshot.update_hint():
            raise
    else:
        if pending or not source_snapshot.update_hint():
            return pending
    return [Finding(catalog_id="api_version_stale", key=f"api_version_stale:source:{os.getpid()}", variant="source")]


class ApiVersionDetector:
    name = "api_version"
    catalog_ids = ("api_version_stale",)
    timing = frozenset({"session_start", "prompt"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=("api_version_stale:",))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        return await asyncio.to_thread(_find, ctx.repo.db_url, time.monotonic() + self.timeout_s)
