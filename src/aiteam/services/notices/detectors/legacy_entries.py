"""E40: active launchers that predate the local service lock."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from aiteam.runtime.legacy_entries import host_legacy_entries
from aiteam.services.notices import install_scope
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope
from aiteam.services.notices.detectors.registration import dir_scope

CATALOG_ID = "legacy_startup_entry"


def _locations(ctx: DetectContext) -> dict[str, Path | None]:
    """Global registration and project fallback have independent lifetimes."""
    global_prefix = install_scope.key_prefix(CATALOG_ID, ctx.host, ctx.codex)
    if not global_prefix:
        return {}
    locations: dict[str, Path | None] = {global_prefix: None}
    directory = install_scope.project_directory(ctx)
    if prefix := install_scope.project_prefix(CATALOG_ID, ctx.host, directory):
        locations[prefix] = Path(directory)
    return locations


def _find(ctx: DetectContext) -> list[Finding]:
    locations = _locations(ctx)
    if not locations:
        raise NoDataError
    database = install_scope.database_path(ctx.repo.db_url)
    findings = []
    for prefix, project in locations.items():
        for entry in host_legacy_entries(ctx.host, database, project, codex=ctx.codex):
            identity = f"{entry.location}\0{entry.code_root}\0{entry.version}"
            key = prefix + hashlib.sha256(identity.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]
            findings.append(Finding(
                catalog_id=CATALOG_ID, key=key, host=ctx.host,
                project_id=dir_scope(project.as_posix()) if project else "",
                params={"ver": entry.version, "location": str(entry.location),
                        "root": str(entry.code_root), "command": entry.update_command},
            ))
    return findings


class LegacyEntriesDetector:
    name = "legacy_entries"
    catalog_ids = (CATALOG_ID,)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.5

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=tuple(_locations(ctx)))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        return await asyncio.to_thread(_find, ctx)
