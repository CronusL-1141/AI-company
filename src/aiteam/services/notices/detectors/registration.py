"""E07 unregistered_dir: the session's folder is not a registered project.

Same judgement the session-start briefing used (exact or longest-prefix
``root_path`` match, the user's dismiss list in ``dismissed_projects.json``),
moved API-side. The notice row is scoped to ``dir:<realpath>`` so it is only
offered to sessions started in that folder.

The detector only looks again when a session starts in that folder, so a folder
nobody returns to would keep its notice open for good. Three ways close it:

* the user declines in the session (``dismiss_project_registration``, or
  ``notice_dismiss`` on the key): dismissed;
* a project is created or re-rooted over the folder (``clear_registered``):
  cleared, for the root and every folder below it;
* ``sweep`` on demand: a folder that no longer exists is cleared, and one not
  seen for ``STALE_AFTER`` expires (status only, the row stays). A later
  session there revives it like any cleared notice.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from aiteam.clock import utc_now
from aiteam.services.notices.detectors import DetectContext, Finding, Scope
from aiteam.services.notices.install_kind import os_data_dir
from aiteam.types import NoticeStatus

CATALOG_ID = "unregistered_dir"
KEY_PREFIX = f"{CATALOG_ID}:"
STALE_AFTER = timedelta(days=7)
# The sweep runs inside requests, at most this often per database and process,
# and checks at most SWEEP_LIMIT folders (the ones not seen for longest first).
SWEEP_EVERY_S = 600.0
SWEEP_LIMIT = 200
_OPEN = (NoticeStatus.ACTIVE.value, NoticeStatus.SNOOZED.value)
_last_sweep: dict[str, float] = {}


def dismissed_file() -> Path:
    return os_data_dir() / "dismissed_projects.json"


def real_dir(cwd: str) -> str:
    """Resolved folder path with forward slashes (blocking; use a thread)."""
    try:
        return str(Path(cwd).expanduser().resolve()).replace("\\", "/").rstrip("/") or "/"
    except (OSError, RuntimeError):
        return cwd.replace("\\", "/").rstrip("/") or "/"


DIR_SCOPE_PREFIX = "dir:"


def dir_scope(real: str) -> str:
    """Pseudo project id for notices bound to one folder (E07's unregistered folder)."""
    return f"{DIR_SCOPE_PREFIX}{real}"


def scope_folder(project_id: str) -> str:
    """The folder a ``dir_scope`` project id stands for; "" for a real project id or none."""
    return project_id[len(DIR_SCOPE_PREFIX):] if project_id.startswith(DIR_SCOPE_PREFIX) else ""


def match_project(real: str, projects: list) -> str:
    """Project id whose root_path equals or contains ``real`` (longest wins)."""
    target = real.lower()
    best, best_len = "", -1
    for project in projects:
        root = (getattr(project, "root_path", "") or "").replace("\\", "/").rstrip("/")
        if not root:
            continue
        lowered = root.lower()
        if (target == lowered or target.startswith(lowered + "/")) and len(lowered) > best_len:
            best, best_len = project.id, len(lowered)
    return best


def _normalize_roots(projects: list) -> list:
    class _P:
        __slots__ = ("id", "root_path")

        def __init__(self, pid: str, root: str) -> None:
            self.id, self.root_path = pid, root

    return [_P(p.id, real_dir(p.root_path)) for p in projects if getattr(p, "root_path", "")]


async def resolve_project_id(repo, cwd: str) -> tuple[str, str]:
    """(project_id or "", resolved folder) for a session folder."""
    if not cwd:
        return "", ""
    projects = await repo.list_projects()
    real, roots = await asyncio.to_thread(lambda: (real_dir(cwd), _normalize_roots(projects)))
    return match_project(real, roots), real


def _load_dismissed() -> list[str]:
    try:
        data = json.loads(dismissed_file().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return []
    values = data.get("dismissed") if isinstance(data, dict) else None
    return [value for value in values if isinstance(value, str)] if isinstance(values, list) else []


def is_dismissed_sync(real: str) -> bool:
    return real.lower() in _load_dismissed()


def dismiss_dir_sync(cwd: str) -> dict:
    """Add a folder to the dismiss list (same file and format as before)."""
    normalized = real_dir(cwd).lower()
    path = dismissed_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    dismissed = _load_dismissed()
    if normalized not in dismissed:
        dismissed.append(normalized)
    data = {"dismissed": dismissed, "updated_at": utc_now().isoformat()}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp",
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"success": True, "dismissed_count": len(dismissed), "cwd": normalized}


async def dismiss_dir(cwd: str) -> dict:
    return await asyncio.to_thread(dismiss_dir_sync, cwd)


class RegistrationDetector:
    """Offer registration once per new session in an unregistered folder."""

    name = "registration"
    catalog_ids = ("unregistered_dir",)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return bool(ctx.cwd)

    def scope(self, ctx: DetectContext) -> Scope:
        real = str(ctx.facts.get("real_dir") or ctx.cwd)
        return Scope(keys=(notice_key(real),))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        real = str(ctx.facts.get("real_dir") or "") or await asyncio.to_thread(real_dir, ctx.cwd)
        if ctx.project_id:
            return []
        project_id, _ = await resolve_project_id(ctx.repo, ctx.cwd)
        if project_id or await asyncio.to_thread(is_dismissed_sync, real):
            return []
        return [Finding(
            catalog_id=CATALOG_ID,
            key=notice_key(real),
            project_id=dir_scope(real),
        )]


def notice_key(real: str) -> str:
    """The E07 key of a resolved folder (``real_dir``)."""
    return f"{KEY_PREFIX}{real}"


def _folder(key: str) -> str:
    return key[len(KEY_PREFIX):]


def _within(folder: str, root: str) -> bool:
    folder, root = folder.lower(), root.lower().rstrip("/")
    return folder == root or folder.startswith(root + "/")


async def clear_registered(repo, root_path: str, now: datetime | None = None) -> int:
    """A project now owns ``root_path``: clear E07 there and in every folder below it.

    Dismissed rows stay dismissed. Returns how many notices were cleared.
    """
    if not root_path:
        return 0
    root = await asyncio.to_thread(real_dir, root_path)
    rows, _ = await repo.list_notices(statuses=_OPEN, catalog_ids=[CATALOG_ID])
    keys = [row.key for row in rows if _within(_folder(row.key), root)]
    return await repo.clear_notices(keys, now or utc_now()) if keys else 0


def _missing(folders: list[str]) -> set[str]:
    return {folder for folder in folders if not os.path.isdir(folder)}


async def sweep(repo, now: datetime | None = None, *, force: bool = False) -> dict[str, int]:
    """Close E07 rows nobody will answer: expire the stale ones, clear the vanished folders.

    Throttled per database (``SWEEP_EVERY_S``) and bounded (``SWEEP_LIMIT``
    folder checks, in a worker thread). No timer: requests call it.
    """
    now = now or utc_now()
    db_key = getattr(repo, "_db_url", "") or ""
    last = _last_sweep.get(db_key)
    if not force and last is not None and time.monotonic() - last < SWEEP_EVERY_S:
        return {}
    _last_sweep[db_key] = time.monotonic()
    rows, _ = await repo.list_notices(statuses=_OPEN, catalog_ids=[CATALOG_ID])
    stale = [row.key for row in rows if row.last_seen_at < now - STALE_AFTER]
    recent = sorted((row for row in rows if row.last_seen_at >= now - STALE_AFTER),
                    key=lambda row: row.last_seen_at)[:SWEEP_LIMIT]
    gone = await asyncio.to_thread(_missing, [_folder(row.key) for row in recent])
    cleared = await repo.clear_notices([row.key for row in recent if _folder(row.key) in gone], now)
    expired = await repo.expire_notices(stale, now) if stale else 0
    return {"cleared": cleared, "expired": expired}
