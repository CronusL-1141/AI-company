"""Prompt Registry routes — Agent template effectiveness statistics.

Effectiveness is derived from AgentActivity rows plus failure-alchemy lessons;
no new database tables are created. (Content-hash version tracking lived here too
until 2026-07-27 — retired unused, see the note above the surviving endpoint.)
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query

from aiteam.api.deps import get_repository
from aiteam.loop.failure_alchemy import FAILURE_ALCHEMY_AUTHOR, FAILURE_ALCHEMY_META_TYPE
from aiteam.services import agent_template_registry
from aiteam.storage.repository import StorageRepository
from aiteam.types import RouteSurface

router = APIRouter(prefix="/api/prompt-registry", tags=["prompt-registry"])
# Sync face of these routes (aiteam.sync.surface): Statistics over session activity.
ROUTE_SURFACE = RouteSurface.session()

_SCOPE = "global"
_SCOPE_ID = "prompt_registry"
_CATEGORY = "prompt_version"


def _compute_hash(content: str) -> str:
    """Return first 12 chars of SHA-256 hex digest for template content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


def _find_template_path(template_name: str) -> Path | None:
    """Locate a template .md file by name (without extension).

    Searches user-level agents dir first, then project plugin agents dir.
    """
    for base in agent_template_registry.template_dirs():
        if not base.exists():
            continue
        candidate = base / f"{template_name}.md"
        if candidate.exists():
            return candidate
    return None


def _read_template_content(template_name: str) -> str | None:
    """Read raw content of a template file, return None if not found."""
    path = _find_template_path(template_name)
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


# NOTE: POST /track and GET /versions retired 2026-07-27 (batch 8b) together with
# the `prompt_version_list` MCP tool. Version tracking only ever recorded a hash when
# something called /track — nothing ever did, so /versions was a permanently empty
# list dressed up as a feature. Effectiveness stats below stand on their own: they are
# computed from real AgentActivity rows and need no version records.

@router.get("/effectiveness")
async def prompt_effectiveness(
    template_name: str = Query("", description="Filter by template; empty = all templates"),
    repo: StorageRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Return effectiveness statistics for Agent templates.

    Aggregates AgentActivity records grouped by agent role (template_name),
    computing success rate, average duration, and failure reasons.

    The agent's role field is matched against template names to link activities.
    Failure-alchemy lessons are attributed the same way: an explicit
    template_name wins, otherwise the assigned agent's role recorded with the
    lesson is matched. Lessons are issue memos on the failed task; entries in
    direction-layer memory predate that and are still counted.

    Args:
        template_name: Optional filter by template name stem.

    Returns:
        List of effectiveness records per template.
    """
    # Two aggregate queries total (was 3 per team: agents + activities + knowledge —
    # 762 round-trips on a 254-team install, plus up to 2000 activity rows per team
    # dragged into Python purely to be counted).
    role_stats, error_samples = await repo.aggregate_activity_stats_by_role()

    index = agent_template_registry.template_name_index()
    # Fuzzy candidates, current templates first so they win a tie.
    candidates = sorted(index.canonical.items(), key=lambda item: (item[1] not in index.current, item[0]))
    wanted_family = index.family(template_name) if template_name else frozenset()
    _match_cache: dict[str, tuple[str, str]] = {}

    def _resolve(role: str) -> tuple[str, str]:
        """(key the role's history is counted under, canonical template it matched), or ("", "") (memoised).

        The plugin namespace (``ai-team-os:``) is dropped first. A known spelling of a
        template (file stem or frontmatter name, current or retired) resolves to its
        canonical name outright. Otherwise current and retired templates compete on
        the same word score (current wins a tie), and a role that lands on a retired
        template keeps its own name as the key: its history is neither dropped nor
        handed to a new template that merely shares a word.
        """
        if role in _match_cache:
            return _match_cache[role]
        plain = agent_template_registry.plain_agent_name(role)
        resolved = ("", "")
        if known := index.resolve(plain):
            resolved = (known, known)
        else:
            role_lower, best_score, best = plain.lower(), 0, ""
            for spelling, canonical in candidates:
                score = sum(1 for w in re.split(r"[\-_\s]+", spelling.lower()) if w and w in role_lower)
                if score > best_score:
                    best_score, best = score, canonical
            if best:
                resolved = ((plain if best in index.retired else best), best)
        _match_cache[role] = resolved
        return resolved

    def _wanted(key: str, matched: str) -> bool:
        """Every key without a filter; with one, keys whose own or matched name is in its alias family."""
        return bool(key) and (not template_name or key in wanted_family or matched in wanted_family)

    def _blank(name: str) -> dict[str, Any]:
        return {
            "template_name": name,
            "total_activities": 0,
            "success_count": 0,
            "failure_count": 0,
            "total_duration_ms": 0,
            "duration_samples": 0,
            "failure_reasons": [],
            "failure_lesson_count": 0,
        }

    stats: dict[str, dict[str, Any]] = {}
    for row in role_stats:
        key, matched = _resolve(row["role"])
        if not _wanted(key, matched):
            continue
        s = stats.setdefault(key, _blank(key))
        s["total_activities"] += row["total"]
        s["success_count"] += row["success"]
        s["failure_count"] += row["failure"]
        s["total_duration_ms"] += row["total_duration_ms"]
        s["duration_samples"] += row["duration_samples"]

    for role, error in error_samples:
        key, _matched = _resolve(role)
        if key not in stats:
            continue
        reasons = stats[key]["failure_reasons"]
        if len(reasons) < 50:
            reasons.append(error[:100])

    # Failure-alchemy lesson counts. No caller has ever passed template_name to
    # process_failure, so counting only explicitly tagged lessons kept this at 0;
    # the assigned agent's role recorded with each lesson closes that gap.
    lesson_keys: list[tuple[str, str]] = [
        (
            (memo.meta or {}).get("template_name", ""),
            (memo.meta or {}).get("agent_role", ""),
        )
        for memo in await repo.list_task_memos_by_author(FAILURE_ALCHEMY_AUTHOR)
        if (memo.meta or {}).get("type") == FAILURE_ALCHEMY_META_TYPE
    ]
    lesson_keys += [
        ((mem.metadata or {}).get("template_name", ""), "")
        for mem in await repo.list_memories_by_metadata_type(FAILURE_ALCHEMY_META_TYPE)
    ]
    for explicit, role in lesson_keys:
        if explicit:
            key = matched = index.resolve(explicit) or agent_template_registry.plain_agent_name(explicit)
        else:
            key, matched = _resolve(role) if role else ("", "")
        if not _wanted(key, matched):
            continue
        stats.setdefault(key, _blank(key))["failure_lesson_count"] += 1

    # Build result list
    result_list: list[dict[str, Any]] = []
    for s in stats.values():
        total = s["total_activities"]
        success_rate = round(s["success_count"] / total * 100, 1) if total > 0 else None
        avg_duration = (
            round(s["total_duration_ms"] / s["duration_samples"])
            if s["duration_samples"] > 0
            else None
        )
        # Deduplicate and truncate failure reasons
        seen: set[str] = set()
        unique_reasons: list[str] = []
        for r in s["failure_reasons"]:
            if r not in seen:
                seen.add(r)
                unique_reasons.append(r)
            if len(unique_reasons) >= 5:
                break

        result_list.append(
            {
                "template_name": s["template_name"],
                "total_activities": total,
                "success_count": s["success_count"],
                "failure_count": s["failure_count"],
                "success_rate_pct": success_rate,
                "avg_duration_ms": avg_duration,
                "top_failure_reasons": unique_reasons,
                "failure_lesson_count": s["failure_lesson_count"],
            }
        )

    result_list.sort(key=lambda x: x["total_activities"], reverse=True)
    response = {"success": True, "effectiveness": result_list, "total": len(result_list)}
    # The template lookup's sentence (design §10.4 A): names may resolve short when the shipped tree is incomplete.
    return {**response, "problem": index.problem} if index.problem else response
