"""Agent template catalogue - the single truth source for ``subagent_type``.

Templates come from three directories, mirroring CC's own resolution order:

    project (<project>/.claude/agents/)  >  user (<config folder>/agents/)  >  plugin (shipped)

The user directory is in the Claude Code config folder of the session a request is
about (``aiteam.paths.cc_config_dir``). The API routes and the task matcher take
both template directories from here.

De-duplication is by frontmatter ``name`` - the only identity CC resolves - with the
highest-precedence source winning. (Keying on the filename stem was a second truth
source: 15 of the 25 templates shipped before the 2026-11 template set had ``stem != name``,
and users' own templates still may.)

This module deliberately lives in the service layer, not behind the HTTP route that
used to own it: the meeting and ecosystem-tagger dispatch builders need the same
catalogue, and a service importing an API route would invert the layering and risk an
import cycle.

Validation policy (2026-08-03 ruling): **templates are an accelerator, not a
whitelist.** The set of types the Agent tool accepts is the OS catalogue *plus* CC's
built-ins, which cannot be enumerated and shift between CC versions. So
``check_subagent_types`` only *reports* - it never rewrites, downgrades or rejects the
type its caller asked for. An unknown name is surfaced as a top-level warning for the
human reading the plan to adjudicate.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiteam.paths import cc_config_dir, own_cc_config_dir
from aiteam.services import agent_frontmatter, agent_template_ledger, managed_paths

# plugin/agents/ inside the repo - this file is src/aiteam/services/agent_template_registry.py
PLUGIN_AGENTS_DIR = Path(__file__).resolve().parents[3] / "plugin" / "agents"
# The same assets inside a wheel (pyproject.toml, [tool.hatch.build.targets.wheel.force-include]).
WHEEL_ASSETS = Path(__file__).resolve().parents[1] / "_shipped"
# Template sources with slot markers (aiteam.services.agent_compose). Not agents: CC
# never reads this directory, and the catalogue below never lists it.
PLUGIN_AGENT_TEMPLATES_DIR = PLUGIN_AGENTS_DIR.parent / "agent-templates"
_SAFE_STEM = re.compile(r"^[\w\-]+$")
logger = logging.getLogger(__name__)
# A plugin's agents are namespaced "<plugin>:<agent>"; plugin names are kebab-case.
_PLUGIN_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]*:")


def user_agents_dir() -> Path:
    """The user's templates: ``agents/`` in the session's Claude Code config folder (for reading)."""
    return cc_config_dir() / "agents"


def writable_user_agents_dir() -> Path:
    """Where a template edit is written: ``agents/`` in this process's own config folder.

    Never the folder a request named (aiteam.api.cc_config_scope): the Dashboard,
    the only writer, names none.
    """
    return own_cc_config_dir() / "agents"


# The lookup's answer: a plugin/-shaped tree, its asset locations and the one problem sentence.
Shipped = agent_template_ledger.Shipped


def shipped() -> Shipped:
    """The one template lookup (design §10.4 A): what the running package itself carries.

    No input: not the session, the config folder, the environment or the request.
    Inside a wheel the assets ride along in ``aiteam/_shipped/`` (pyproject
    force-include); a source checkout or editable install has ``plugin/`` beside the
    package. The first that exists is checked by ``agent_template_ledger.shipped_tree``
    on every call; an incomplete tree is still returned, with ``problem`` saying what
    is missing.
    """
    for root in (WHEEL_ASSETS, PLUGIN_AGENTS_DIR.parent):
        if root.is_dir():
            return agent_template_ledger.shipped_tree(root)
    return Shipped(None, f"分发模板不在这次安装里：包 {WHEEL_ASSETS.parent} 里没有 _shipped/，旁边也没有 plugin/"
                         "（安装不完整）。重新安装 ai-team-os；合成可以用 --templates 指定模板源目录")


def plugin_agents_dir() -> Path:
    """The shipped templates: ``agents/`` in :func:`shipped`'s tree."""
    return shipped().agents


def template_dirs() -> tuple[Path, Path]:
    """(user, plugin) template directories, user first: a user template overrides a shipped one."""
    return user_agents_dir(), plugin_agents_dir()


def template_names() -> list[str]:
    """Sorted stems of every template file in both directories (safe names only)."""
    return sorted({path.stem for base in template_dirs() if base.exists()
                   for path in base.glob("*.md") if _SAFE_STEM.match(path.stem)})


def plain_agent_name(name: str) -> str:
    """``name`` without a plugin namespace: CC names a plugin's agents ``<plugin>:<agent>``."""
    name = name.strip()
    return _PLUGIN_PREFIX.sub("", name, count=1) or name


@dataclass(frozen=True)
class TemplateNameIndex:
    """Every spelling of a known template (file stem, frontmatter name, current or retired) and its canonical name.

    The canonical name is the frontmatter name, the identity CC dispatches by. Used
    to attribute recorded history: a retired template's history stays with that
    template (and its aliases), never with a current one that merely shares a word.
    """

    canonical: Mapping[str, str]
    current: frozenset[str]
    retired: frozenset[str]
    families: Mapping[str, frozenset[str]]
    problem: str = ""  # the lookup's sentence when the shipped tree is incomplete (shipped().problem)

    def resolve(self, name: str) -> str | None:
        return self.canonical.get(plain_agent_name(name))

    def family(self, name: str) -> frozenset[str]:
        """Canonical names that answer to ``name``: its own and its aliases' (just ``name`` when unknown)."""
        plain = plain_agent_name(name)
        canonical = self.canonical.get(plain, plain)
        return self.families.get(canonical, frozenset({canonical}))


def _alias_table(tree: Shipped) -> dict[str, Any]:
    """``tree``'s alias table (retired names, families, successors); {} when it has none."""
    try:
        table = json.loads(tree.aliases.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return table if isinstance(table, dict) else {}


def template_name_index() -> TemplateNameIndex:
    """Index the current templates (user and plugin folders) and the retired ones (the alias table).

    The shipped templates and the alias table come from :func:`shipped`, and so does ``problem``.
    """
    tree = shipped()
    aliases = _alias_table(tree)
    retired_names = aliases.get("retired") if isinstance(aliases.get("retired"), dict) else {}
    canonical: dict[str, str] = {}
    for stem, name in retired_names.items():
        canonical[stem] = canonical[name] = name
    current: set[str] = set()
    for base in (user_agents_dir(), tree.agents):
        for path in sorted(base.glob("*.md")) if base.is_dir() else []:
            meta = parse_template(path)
            if meta:
                canonical[path.stem] = canonical[meta["name"]] = meta["name"]
                current.add(meta["name"])
    families: dict[str, frozenset[str]] = {}
    for group in aliases.get("families") or []:
        for name in group:
            families[name] = frozenset(group)
    return TemplateNameIndex(canonical, frozenset(current), frozenset(set(retired_names.values()) - current),
                             families, tree.problem)


def template_predecessors() -> dict[str, frozenset[str]]:
    """Shipped template -> the file names of the templates whose work it took over.

    From the alias table's ``successors`` (design §6: which template took over each
    one the OS shipped before; checked by I36), the one place that maps old template
    names to the work-shape templates. The task matcher reads it, so a task tagged
    the old way ("backend", "qa") still reaches an agent of the successor.
    """
    successors = _alias_table(shipped()).get("successors")
    predecessors: dict[str, set[str]] = {}
    for stem, successor in (successors.items() if isinstance(successors, dict) else ()):
        if isinstance(successor, str) and successor != stem:
            predecessors.setdefault(successor, set()).add(stem)
    return {name: frozenset(stems) for name, stems in predecessors.items()}


_LISTED_PER_STATE = 20
_STATE_HINTS = {
    "stale": "是 OS 的旧版本：源码安装运行 python3 install.py --update（或 scripts/update.py）刷新；"
             "插件安装下这些副本会顶替插件自带的模板，删掉即可",
    "retired": "是已退役模板的 OS 原样字节：源码安装下次更新时清理；插件安装直接删掉这些文件",
    "modified": "不是 OS 发布过的任何版本（用户改过，或自己写的同名文件）：安装、更新、卸载都不动；"
                "想换回分发版就先删掉再更新",
    "retired_modified": "退役模板的名字、但不是 OS 发布过的字节（用户改过）：安装器不动，用不上就自行删除",
    "unknown": "无法判定（读不出）：安装、更新、卸载都不写不删；修好权限后重新运行",
}


def installed_template_status() -> dict[str, Any]:
    """How the config folder's ``agents/`` stands against the shipped templates and the ledger.

    For ``os_health_check`` (and so /os-doctor): counts per state, the files behind
    every state that needs a look, and what to do about them (design §10.4). Read-only.
    The shipped side is :func:`shipped`; whether copies are expected at all is the main
    chain owner's answer, the rule E11 uses: a plugin-owned folder needs none.
    """
    from aiteam.paths import main_chain_owner  # noqa: PLC0415

    tree = shipped()
    if tree.problem:
        return {"status": "unavailable", "reason": tree.problem}
    installed = user_agents_dir()
    copies = agent_template_ledger.classify(installed, tree.agents, agent_template_ledger.load(tree.ledger),
                                            root=installed.parent)
    counts = agent_template_ledger.counts(copies)
    plugin = main_chain_owner().get("installed_by") == "plugin"
    if plugin:
        counts.pop("missing")  # a plugin install runs the plugin's own templates; copies are optional
    section: dict[str, Any] = {"status": "ok", "agents_dir": str(installed), "shipped": str(tree.agents),
                               "install": "plugin" if plugin else "source", "counts": counts}
    if any(counts.get(state) for state in ("stale", "retired", "missing")):
        section["status"] = "attention"
    for state, hint in _STATE_HINTS.items():
        names = [c.name for c in copies if c.state.value == state]
        if names:
            section[state] = {"files": names[:_LISTED_PER_STATE], "hint": hint}
    links = managed_paths.group_links((c.installed, c.link) for c in copies if c.state.value == "linked")
    if links:
        section["linked"] = dict(files=[c.name for c in copies if c.state.value == "linked"][:_LISTED_PER_STATE],
                                 links=[str(link) for link in links], hint=(
            "在用户自己的链接处（" + "；".join(managed_paths.describe_link(link) for link in links)
            + "）：安装、更新、卸载都跳过，不往里装、不刷新也不删除模板。要由 OS 安装，把链接换成普通目录"
              "后重新运行 python3 install.py；或自行把要用的模板拷进去"))
    if counts.get("missing"):
        section["missing"] = {"files": [c.name for c in copies if c.state.value == "missing"],
                              "hint": "分发模板没装上：源码安装运行 python3 install.py --update"}
    behind = _stale_project_versions(tree.templates)
    if behind:
        section["status"] = "attention"
        section["project_composed"] = {
            "files": behind,
            "hint": "这个项目的合成版落后于已装的模板源：在项目根运行 aiteam agents compose 重新合成并提交",
        }
    return section


def _stale_project_versions(templates: Path) -> list[str]:
    """Composed project agents (this session's project) built from a template source that has changed since."""
    from aiteam.services.agent_compose import stale_compositions  # noqa: PLC0415

    project = project_agents_dir(None)
    if project is None or not templates.is_dir():
        return []
    try:
        stale = stale_compositions(project, templates)
    except (OSError, UnicodeError):
        return []  # advisory only: an unreadable file is not reported as behind
    return [item.name for item in stale if item.name.endswith(".md")]


# The one subagent_type this repo is allowed to hardcode as a fallback: a CC built-in
# that exists even without the OS plugin installed. It is NOT in the template
# catalogue, so it is added explicitly - this is a single sanctioned default, not an
# enumeration of CC's built-in types (which would go stale on every CC release).
FALLBACK_SUBAGENT_TYPE = "general-purpose"

_UNKNOWN_TEMPLATE_MESSAGE = (
    "{name} 不在模板库:若是 CC 内置类型可直接用;"
    "若是拼写错误,建议就近模板 {suggestions} 或 {fallback} + 原 prompt。"
    "OS 不拦截,已按原样放行,由读计划的人定夺。"
)


def project_agents_dir(project_dir: str | None) -> Path | None:
    """Resolve <project>/.claude/agents for the caller's project directory."""
    raw = (project_dir or os.environ.get("CLAUDE_PROJECT_DIR") or "").strip()
    if not raw:
        return None
    try:
        import urllib.parse  # noqa: PLC0415

        path = Path(urllib.parse.unquote(raw)).expanduser()
    except Exception:
        return None
    candidate = path / ".claude" / "agents"
    return candidate if candidate.is_dir() else None


def template_sources(project_dir: str | None) -> list[tuple[str, Path]]:
    """Ordered (source label, directory) pairs - highest precedence first."""
    sources: list[tuple[str, Path]] = []
    proj = project_agents_dir(project_dir)
    if proj is not None:
        sources.append(("project", proj))
    sources.append(("user", user_agents_dir()))
    sources.append(("plugin", plugin_agents_dir()))
    return sources


def inspect_template(path: Path) -> tuple[dict[str, Any] | None, str]:
    """(metadata, "") for a well-formed template, (None, reason) for one that is not.

    Frontmatter is parsed as YAML between the first two lines that are exactly
    ``---`` (aiteam.services.agent_frontmatter), never scraped with a regex or split
    on the substring: a regex for ``^name:`` silently matches an example line in the
    body when the template itself declares no name, and a ``---`` inside a
    description cut the metadata short. A repeated key or a list used as a key
    makes the template invalid: which value CC keeps is not ours to guess.
    """
    try:
        meta, body = agent_frontmatter.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, agent_frontmatter.FrontmatterError) as exc:
        return None, str(exc)
    meta["filename"] = path.stem
    # Identity CC resolves subagent_type against; stem is only a fallback for
    # templates that omit (or blank out) the frontmatter name.
    declared = meta.get("name")
    meta["name"] = declared.strip() if isinstance(declared, str) and declared.strip() else path.stem
    meta["body_preview"] = "\n".join(body).strip()[:200]
    return meta, ""


def parse_template(path: Path) -> dict[str, Any] | None:
    """Template metadata, or None when the file is not a well-formed template (see inspect_template)."""
    return inspect_template(path)[0]


def find_template(name: str, project_dir: str | None) -> dict[str, Any] | None:
    """Get-by-name: {meta, content, source} from the first source that has ``name``, or None.

    ``name`` is the file stem or the frontmatter name the listing reports (the identity
    CC resolves): 15 of the 25 templates shipped before the 2026-11 set had a stem
    that differs from the declared name.
    """
    for label, directory in template_sources(project_dir):
        stem = directory / f"{name}.md"
        candidates = [stem] if stem.is_file() else sorted(directory.glob("*.md")) if directory.is_dir() else []
        for path in candidates:
            meta = parse_template(path)
            if path == stem or (meta and meta.get("name") == name):
                meta = {**(meta or {}), "source": label}
                return {"meta": meta, "content": path.read_text(encoding="utf-8"), "source": label}
    return None


def collect_templates(project_dir: str | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scan every source once; return (deduped templates, per-source report)."""
    seen: dict[str, dict[str, Any]] = {}
    report: dict[str, Any] = {}
    for label, directory in template_sources(project_dir):
        found = 0
        invalid: list[dict[str, str]] = []
        if directory.is_dir():
            # Recursive, like CC itself: a template in a subdirectory still resolves.
            for f in sorted(directory.rglob("*.md")):
                meta, error = inspect_template(f)
                if not meta:
                    # One broken file is reported and skipped; it never stops the scan.
                    logger.warning("agent template skipped: %s (%s)", f, error)
                    invalid.append({"file": str(f), "error": error})
                    continue
                found += 1
                # Keyed on the frontmatter name (stem fallback applied in
                # parse_template) - the same identity CC resolves.
                # Highest-precedence source wins - later sources never override.
                if meta["name"] in seen:
                    continue
                meta["source"] = label
                seen[meta["name"]] = meta
        report[label] = {"dir": str(directory), "found": found}
        problem = shipped().problem if label == "plugin" else ""
        if problem:
            report[label]["problem"] = problem
        if invalid:
            report[label]["invalid"] = invalid
    templates = [seen[k] for k in sorted(seen)]
    return templates, report


def known_template_names(project_dir: str | None = None) -> set[str]:
    """Every template name CC can resolve from the three sources."""
    templates, _report = collect_templates(project_dir)
    return {str(t["name"]) for t in templates}


def known_subagent_types(project_dir: str | None = None) -> set[str]:
    """Template names plus the one sanctioned hardcoded fallback.

    Deliberately *not* the full set the Agent tool accepts - CC's built-ins are
    unenumerable. Anything outside this set is reported, never blocked.
    """
    return known_template_names(project_dir) | {FALLBACK_SUBAGENT_TYPE}


def suggest_templates(name: str, candidates: Iterable[str], limit: int = 3) -> list[str]:
    """Closest template names by plain string similarity (stdlib only)."""
    return difflib.get_close_matches(name, sorted(candidates), n=limit, cutoff=0.5)


def check_subagent_types(
    usages: Iterable[tuple[str, str]],
    *,
    project_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Report subagent_types absent from the catalogue - report only, never rewrite.

    Args:
        usages: (subagent_type, label of what would be spawned with it) pairs.
        project_dir: Project directory whose .claude/agents also counts as a source.

    Returns:
        One entry per distinct unknown type, each with the affected labels, the
        closest template names and a ready-to-show message. Empty list = all known.
    """
    known = known_subagent_types(project_dir)
    unknown: dict[str, list[str]] = {}
    for subagent_type, label in usages:
        name = (subagent_type or "").strip()
        if not name or name in known:
            continue
        unknown.setdefault(name, [])
        if label and label not in unknown[name]:
            unknown[name].append(label)

    warnings: list[dict[str, Any]] = []
    for name in sorted(unknown):
        closest = suggest_templates(name, known)
        warnings.append({
            "subagent_type": name,
            "used_by": unknown[name],
            "closest_templates": closest,
            "message": _UNKNOWN_TEMPLATE_MESSAGE.format(
                name=name,
                suggestions="/".join(closest) if closest else "(无相近模板)",
                fallback=FALLBACK_SUBAGENT_TYPE,
            ),
        })
    return warnings
