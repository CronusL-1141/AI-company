"""E33 project_agents_behind: this project's composed agents lag behind the installed templates.

``aiteam agents compose`` writes ``.claude/agents/<name>.md`` (and, for Codex,
``.codex/agents/<name>.toml``) with the sha256 of the template source it composed
from in a header comment. Once the installed template sources (the ones compose
reads, ``agent_template_registry.shipped``) change, the project keeps dispatching
the older text until someone composes again (docs/agent-templates-v2-design.md §7.4,
§7.5).

Each host is told about its own folder, once per set of stale files. One canonical
folder (``real_dir``, the resolved session folder the ledger already computes) is the
key, the clearing scope and the delivery scope (``dir_scope``): a session elsewhere,
or the same session resumed elsewhere, never hears of it. The hit is not bound to the
session that found it: who hears it, and how often, is the ledger's ``once`` unit
(docs/user-notice-design.md §17.9). A composed file at or under a link is left out:
compose never writes there (design §10.4 B). Read-only: each composed file and its
template source are read whole (the header comment, the source's sha256), the alias
table only when something is retired. Without installed template sources, or with one of them or a composed file
unreadable, there is no evidence either way: no data.

A template the installed OS retired (its source gone, another template taking over its
work in the alias table) is the largest change of all, and compose cannot redo it as it
is: compose refuses the folder while a fill names it (design §7.4, last row). It is
reported with the rest, under the "retired" variants, which tell the model to change
that fill first and name what took over. A source that is gone with no successor
recorded is not a retirement this OS knows of (an incomplete install, or nothing took
over): no data.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from aiteam.services import agent_compose, agent_template_registry, managed_paths
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope
from aiteam.services.notices.detectors.registration import dir_scope

CATALOG_ID = "project_agents_behind"
FOLDERS = {"cc": agent_compose.AGENTS_DIR, "codex": agent_compose.CODEX_AGENTS_DIR}
RETIRED = "retired"  # the state of a composed file whose template the installed OS retired, in the key
# (host, any retired) -> catalog variant: Codex names its trust condition, a retirement changes the steps.
VARIANTS = {("cc", False): "", ("codex", False): "codex", ("cc", True): "retired", ("codex", True): "codex_retired"}


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _folder(ctx: DetectContext) -> str:
    """The canonical session folder (``real_dir``), shared with the ledger's delivery scope."""
    return str(ctx.facts.get("real_dir") or "")


def _prefix(ctx: DetectContext) -> str:
    return f"{CATALOG_ID}:{ctx.host}:{_sha8(_folder(ctx))}:"


def stale(root: Path, host: str) -> tuple[list[agent_compose.StaleComposition], dict[str, str]]:
    """The composed agents of ``host``'s folder in project ``root`` behind the installed template sources.

    With them, for those whose template was retired: template name -> the one that took over.
    Raises NoDataError where that cannot be told.
    """
    folder = root / FOLDERS[host]
    if not folder.is_dir():
        return [], {}
    templates = agent_template_registry.shipped().templates
    if not templates.is_dir():
        raise NoDataError
    try:
        behind = agent_compose.stale_compositions(folder, templates)
    except (OSError, UnicodeError) as exc:
        raise NoDataError from exc
    behind = [item for item in behind if managed_paths.inspect(root, folder / item.name).kind != "linked"]
    gone = sorted({Path(item.name).stem for item in behind if item.current is None})
    if not gone:
        return behind, {}
    successors = {stem: name for name, stems in agent_template_registry.template_predecessors().items()
                  for stem in stems}
    if any(stem not in successors for stem in gone):
        raise NoDataError  # gone without a successor on record: not a retirement this OS knows of
    return behind, {stem: successors[stem] for stem in gone}


class ProjectAgentsDetector:
    """One key per host, folder and set of stale composed agents."""

    name = "project_agents"
    catalog_ids = (CATALOG_ID,)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return bool(_folder(ctx))

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=(_prefix(ctx),), project_id=dir_scope(_folder(ctx)))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        behind, retired = await asyncio.to_thread(stale, Path(_folder(ctx)), ctx.host)
        if not behind:
            return []
        state = "\n".join(f"{item.name} {item.built_from} {item.current or RETIRED}" for item in behind)
        params = {"n": len(behind), "r": len(retired),
                  "retired": ", ".join(f"{stem} -> {name}" for stem, name in retired.items())}
        return [Finding(catalog_id=CATALOG_ID, key=f"{_prefix(ctx)}{_sha8(state)}", params=params,
                        variant=VARIANTS[(ctx.host, bool(retired))], project_id=dir_scope(_folder(ctx)),
                        host=ctx.host)]
