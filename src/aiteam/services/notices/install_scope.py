"""Notice keys bound to a host's local configuration folder."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.engine import make_url

from aiteam import paths
from aiteam.runtime import registry
from aiteam.services.codex_home import resolve_installation
from aiteam.types import CodexInstallation, PendingRequest

if TYPE_CHECKING:
    from aiteam.services.notices.detectors import DetectContext


def project_directory(ctx: DetectContext) -> str:
    """Use the folder the ledger resolved for this request, never the API's own cwd."""
    real = ctx.facts.get("real_dir")
    return real if ctx.host == "cc" and isinstance(real, str) and Path(ctx.cwd).is_absolute() else ""


def database_path(db_url: str) -> Path | None:
    """Only a repository backed by an absolute path can have a registered service."""
    database = make_url(db_url).database
    return Path(database) if database and Path(database).is_absolute() else None


def service_target(db_url: str) -> tuple[Path | None, str | None]:
    """This service's database file and the address it listens on; None for what is not known."""
    path = database_path(db_url)
    if path is None:
        return None, None
    try:
        running = registry.load(path)
    except registry.RuntimeConflict:
        return path, None
    return path, running.url if running is not None and running.pid == os.getpid() else None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


async def reported_installation(req: PendingRequest) -> CodexInstallation | None:
    """Bind only this request. A resumed thread can have another home before its first event."""
    raw = req.facts.codex_home_dir
    if req.host != "codex" or not raw or "\x00" in raw or "\ufffd" in raw:
        return None
    return await asyncio.to_thread(resolve_installation, Path(raw))


def key_prefix(catalog_id: str, host: str, codex: CodexInstallation | None = None) -> str | None:
    """The same configuration owns detection, clearing, delivery and deferred checks."""
    try:
        if host == "cc":
            folder = paths.cc_config_dir()
        elif codex is not None:
            folder = codex.home
        else:
            return None
    except (RuntimeError, ValueError):
        return None
    return f"{catalog_id}:install:{host}:{_digest(str(folder))}:"


def project_prefix(catalog_id: str, host: str, directory: str) -> str | None:
    """An installation may serve several directories with different project MCP entries."""
    if host != "cc" or not directory or not Path(directory).is_absolute():
        return None
    prefix = key_prefix(catalog_id, host)
    if prefix is None:
        return None
    return f"{catalog_id}:project:{_digest(prefix)}:{_digest(directory)}:"
