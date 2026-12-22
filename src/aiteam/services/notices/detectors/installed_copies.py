"""E11 installed_copy_stale: installed copies lag behind the files they came from.

Two variants, by who owns the global copies of the session's config folder: its
main chain's owner (``aiteam.paths.main_chain_owner``: the owner record next to
the copies, or for a chain installed before owner records the older machine-wide
rule), so a source install elsewhere on the machine does not claim a plugin's
copies, nor the other way round:

* source install (default variant): the source installer put a hook chain, skills,
  agents, commands and loop.md under the Claude Code folder. The baseline is the
  source tree of this API (its ``plugin/`` folder), falling back to the tree recorded
  in ``install_path.txt``. The hook chain is compared once (docs/atomic-install-design.md
  §3.10): the version its CURRENT names against the name the baseline's hook files
  give (``hook_versions.Release``: the files the baseline ``install.py`` distributes,
  read from its literals without executing it), and whether that version folder and
  the entry stubs are whole (``hook_versions.current``, the one judge); a behind chain
  is the ``chain_behind`` variant. The agent templates, skills, commands and loop.md
  count only when the installers' own ownership rule (the template and asset ledgers,
  ``agent_template_ledger.classify`` / ``classify_assets``) says a copy is an older
  version the OS shipped: an edited copy, the user's own file with a shipped name, a
  link or a folder is kept by the installers and is not offered for replacement here
  either; without a readable ledger none of that kind is offered. A copy at or under a
  link below the config folder is the user's arrangement and never takes part; it is
  listed in ``CopyDiff.skipped`` so the preview can name it. The config folder itself
  may be a link and is used through it.
* plugin install (``plugin_sync_failed``): auto_install re-syncs the global hook
  copies itself (E12); when that fails it records ``sync_failed`` in
  install-state.json, and this detector reports it.

The comparison is cached on a stat signature: on the installed side the identity
of every level from the config folder down (``managed_paths.chain_identity``) plus
the copy's own size and mtime, never following a link; on the source side size and
mtime. Moving a folder away and linking it back is therefore a change even though
every file keeps its bytes. An unchanged install costs one stat pass per request.
:func:`compare_sync` is shared with ``services.config_change``, which previews
and applies the fix for the default variant.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import aiteam
from aiteam.hooks import hook_versions
from aiteam.paths import main_chain_owner
from aiteam.services import agent_template_ledger, managed_paths
from aiteam.services.notices import install_kind
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope

RUNTIME_HOOKS_DIRNAME = "ai-team-os"
_VERSION = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_MAX_LISTED = 50
_cache: dict[str, object] = {}


@dataclass(frozen=True)
class StaleCopy:
    """One installed file that differs from (or is missing next to) its baseline."""

    relative: str  # path under the Claude Code folder, e.g. "hooks/ai-team-os/x.py"
    installed: Path
    source: Path
    missing: bool = False


@dataclass(frozen=True)
class StaleChain:
    """The hook chain runs another version than the baseline gives (or is not whole)."""

    relative: str   # "hooks/ai-team-os"
    chain: Path
    source: Path    # the baseline's plugin/hooks
    current: str    # what CURRENT names ("none", or "flat" before the first switch)
    expected: str   # the baseline's version name
    problems: tuple[hook_versions.Note, ...] = ()


LINKED_REASON = "at or under a link: the user's own arrangement, left as it is"


@dataclass(frozen=True)
class SkippedCopy:
    """A copy the installers leave alone, never offered for replacement: at or under the user's link, or the
    user's own file under a hook entry name (``hook_versions.current``'s ``kept``, as an install keeps it)."""

    relative: str
    installed: Path
    link: Path | None
    reason: str = LINKED_REASON


@dataclass(frozen=True)
class Baseline:
    """Where the expected files come from."""

    root: Path
    branch: str = ""
    version: str = ""

    @property
    def plugin(self) -> Path:
        return self.root / "plugin"


@dataclass(frozen=True)
class CopyDiff:
    """Result of one comparison: the baseline and every stale copy."""

    baseline: Baseline
    config_dir: Path
    stale: tuple[StaleCopy, ...] = field(default_factory=tuple)
    skipped: tuple[SkippedCopy, ...] = field(default_factory=tuple)
    chain: StaleChain | None = None

    @property
    def behind(self) -> int:
        """How many things are behind: each stale copy, and the chain as one."""
        return len(self.stale) + (self.chain is not None)

    @property
    def digest(self) -> str:
        lines = [item.relative for item in self.stale]
        if self.chain is not None:
            lines.append(f"{self.chain.relative}:{self.chain.current}->{self.chain.expected}")
        return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:8]

    @property
    def key(self) -> str:
        return f"installed_copy_stale:cc:{self.digest}"


def _api_source_root() -> Path | None:
    """The checkout this API runs from (editable install), when it ships ``plugin/``."""
    root = Path(aiteam.__file__).resolve().parents[2]
    return root if (root / "plugin" / "hooks").is_dir() else None


def _recorded_source_root() -> Path | None:
    try:
        text = (install_kind.os_data_dir() / "install_path.txt").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    root = Path(text).expanduser() if text else None
    return root if root is not None and (root / "plugin" / "hooks").is_dir() else None


def git_branch(root: Path) -> str:
    """Current branch of a checkout, read from files (worktrees included); "" when unknown."""
    dot_git = root / ".git"
    try:
        if dot_git.is_file():
            pointer = dot_git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir:"):
                return ""
            git_dir = Path(pointer.split(":", 1)[1].strip())
            if not git_dir.is_absolute():
                git_dir = (root / git_dir).resolve()
        else:
            git_dir = dot_git
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/"):]
    return f"detached {head[:8]}" if head else ""


def _read_version(root: Path) -> str:
    try:
        match = _VERSION.search((root / "src" / "aiteam" / "__init__.py").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return ""
    return match.group(1) if match else ""


def baseline_at(root: Path) -> Baseline:
    """The baseline of the source tree at ``root``: its branch and version, read from files."""
    return Baseline(root=root, branch=git_branch(root), version=_read_version(root))


def source_baseline() -> Baseline | None:
    """Baseline for a source install: this API's tree, else the recorded install tree."""
    root = _api_source_root() or _recorded_source_root()
    return None if root is None else baseline_at(root)


def _installer_literals(baseline: Baseline) -> dict[str, object] | None:
    """The hook lists of the baseline ``install.py``, read from its literals (never executed); None when unreadable."""
    try:
        tree = ast.parse((baseline.root / "install.py").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError, ValueError):
        return None
    assigned: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            assigned[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assigned[node.target.id] = node.value
    if "HOOK_SURFACE" in assigned:  # the name of the table up to v1.19.0, when every hook ran a process
        assigned.setdefault("PROCESS_HOOKS", assigned["HOOK_SURFACE"])
    try:
        return {name: ast.literal_eval(assigned[name])
                for name in ("PROCESS_HOOKS", "HOOK_SUPPORT_MODULES", "RETIRED_HOOK_SCRIPTS", "PLUGIN_CHAIN_FILES")
                if name in assigned}
    except ValueError:
        return None


def _names(value: object) -> tuple[str, ...]:
    return tuple(str(name) for name in value) if isinstance(value, (tuple, list)) else ()


def distributed_entries(baseline: Baseline) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """(the entries the baseline installer registers, the modules they load); None when unreadable."""
    values = _installer_literals(baseline) or {}
    surface = values.get("PROCESS_HOOKS")
    if not isinstance(surface, list):
        return None
    entries: dict[str, None] = {}
    try:
        for _event, _matcher, rows in surface:
            for row in rows:
                entries[str(row[0])] = None
    except (TypeError, ValueError, IndexError):
        return None
    return tuple(entries), _names(values.get("HOOK_SUPPORT_MODULES"))


def baseline_release(baseline: Baseline) -> tuple[hook_versions.Release, tuple[str, ...], tuple[str, ...]] | None:
    """(the hook chain the baseline installs, the other names a flat chain of it held, its retired entries).

    None when it cannot be read.
    """
    found = distributed_entries(baseline)
    if found is None:
        return None
    entries, support = found
    values = _installer_literals(baseline) or {}
    try:
        release = hook_versions.Release.from_folder(baseline.plugin / "hooks", entries + support, entries,
                                                    baseline.version or "unknown")
    except OSError:
        return None
    return release, (*support, *_names(values.get("PLUGIN_CHAIN_FILES"))), _names(values.get("RETIRED_HOOK_SCRIPTS"))


def _pairs(baseline: Baseline, templates: agent_template_ledger.Shipped,
           config_dir: Path) -> Iterable[tuple[str, Path, Path]]:
    """(relative path, installed file, baseline file) of every agent template, skill, command and loop.md."""
    for source in sorted(templates.agents.glob("*.md")):
        yield f"agents/{source.name}", config_dir / "agents" / source.name, source
    for relative, source in agent_template_ledger.shipped_assets(baseline.plugin).items():
        yield relative, config_dir / relative, source


def _identity(path: Path) -> tuple[int, ...] | None:
    """Cache identity of a file E11 reads through any link (the ledger, a shipped source)."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns


def _source_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _ledger_copies(baseline: Baseline, templates: agent_template_ledger.Shipped,
                   config_dir: Path) -> dict[str, agent_template_ledger.InstalledCopy]:
    """The installers' own verdict on every agent template, skill, command and loop.md, by relative path.

    A kind whose ledger cannot be read is absent ({}: nothing of it is offered).
    """
    copies: dict[str, agent_template_ledger.InstalledCopy] = {}
    try:  # classify itself never raises (design §10.4 B)
        ledger = agent_template_ledger.load(templates.ledger)
        copies.update({f"agents/{copy.name}": copy for copy in agent_template_ledger.classify(
            config_dir / "agents", templates.agents, ledger, root=config_dir)})
    except agent_template_ledger.LedgerError:
        pass
    try:
        assets = agent_template_ledger.load(baseline.plugin / agent_template_ledger.ASSET_LEDGER_IN_PLUGIN)
        copies.update({copy.name: copy for copy in agent_template_ledger.classify_assets(
            config_dir, baseline.plugin, assets)})
    except agent_template_ledger.LedgerError:
        pass
    return copies


def _judge(relative: str, installed: Path, source: Path,
           copies: dict[str, agent_template_ledger.InstalledCopy]) -> StaleCopy | SkippedCopy | None:
    """One copy by the action table's E11 column (design §10.4 B); None when it takes no part."""
    state = agent_template_ledger.CopyState
    copy = copies.get(relative)
    if copy is not None and copy.state is state.LINKED:
        return SkippedCopy(relative, installed, copy.link)
    return StaleCopy(relative, installed, source) if copy is not None and copy.state is state.STALE else None


def _chain_signature(config_dir: Path, chain: Path, source: Path) -> tuple:
    """What a cached chain verdict must change with: CURRENT, its version's files, the stubs, the sources."""
    name, _problem = hook_versions.read_current(config_dir, chain)
    folder = chain / hook_versions.VERSIONS / (name or "-")
    installed = [chain / hook_versions.CURRENT, folder / hook_versions.MANIFEST, *sorted(
        path for path in (folder.iterdir() if name and folder.is_dir() else ())), *sorted(chain.glob("*.py"))]
    return (managed_paths.chain_identity(config_dir, chain),
            tuple((str(path), managed_paths.signature(config_dir, path)) for path in installed),
            tuple((path.name, _identity(path)) for path in sorted(source.glob("*.py"))))


def _judge_chain(baseline: Baseline, config_dir: Path) -> tuple[StaleChain | None, list[SkippedCopy]]:
    """The hook chain against the baseline's version (``hook_versions.current``, the one judge).

    (the chain when it is behind or not whole, else None; what the user keeps there: the
    chain folder at their link, or their link or file under an entry name).
    """
    found = baseline_release(baseline)
    if found is None:
        return None, []
    release, flat_names, retired = found
    chain = config_dir / "hooks" / RUNTIME_HOOKS_DIRNAME
    status = hook_versions.current(config_dir, chain, known=(*release.files, *flat_names, *retired))
    relative = f"hooks/{RUNTIME_HOOKS_DIRNAME}"
    if status.layout == "linked":
        return None, [SkippedCopy(relative, chain, status.link)]
    kept = [SkippedCopy(note.path.relative_to(config_dir).as_posix(), note.path, note.link,
                        LINKED_REASON if note.state == "linked" else note.reason) for note in status.kept]
    if status.whole and status.name == release.name:
        return None, kept
    current = status.name or ("flat" if status.layout == "flat" else "none")
    return StaleChain(relative, chain, baseline.plugin / "hooks", current, release.name, tuple(status.problems)), kept


def compare_sync(baseline: Baseline | None = None, config_dir: Path | None = None) -> CopyDiff | None:
    """Blocking comparison for a source install; None when there is no baseline."""
    baseline = baseline or source_baseline()
    if baseline is None:
        return None
    config_dir = config_dir or install_kind.cc_config_dir()
    templates = agent_template_ledger.shipped_tree(baseline.plugin)
    pairs = list(_pairs(baseline, templates, config_dir))
    chain = config_dir / "hooks" / RUNTIME_HOOKS_DIRNAME
    signature = (str(baseline.root), str(config_dir), baseline.version, _identity(templates.ledger),
                 _identity(baseline.plugin / agent_template_ledger.ASSET_LEDGER_IN_PLUGIN),
                 _identity(baseline.root / "install.py"),
                 _chain_signature(config_dir, chain, baseline.plugin / "hooks"),
                 tuple((relative, managed_paths.chain_identity(config_dir, installed),
                        managed_paths.signature(config_dir, installed), _identity(source))
                       for relative, installed, source in pairs))
    cached = _cache.get("diff")
    if _cache.get("signature") == signature and isinstance(cached, CopyDiff):
        # The branch may change without touching a compared file.
        return CopyDiff(baseline=baseline, config_dir=config_dir, stale=cached.stale, skipped=cached.skipped,
                        chain=cached.chain)
    copies = _ledger_copies(baseline, templates, config_dir)
    judged = [_judge(*pair, copies) for pair in pairs]
    stale_chain, kept = _judge_chain(baseline, config_dir)
    diff = CopyDiff(baseline=baseline, config_dir=config_dir,
                    stale=tuple(item for item in judged if isinstance(item, StaleCopy)),
                    skipped=(*(item for item in judged if isinstance(item, SkippedCopy)), *kept),
                    chain=stale_chain)
    _cache.update(signature=signature, diff=diff)
    return diff


def plugin_sync_failure() -> tuple[int, list[str]] | None:
    """(count, script names) auto_install could not re-sync (install-state ``sync_failed``)."""
    try:
        state = json.loads((install_kind.os_data_dir() / "install-state.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    failed = state.get("sync_failed") if isinstance(state, dict) else None
    if not isinstance(failed, dict):
        return None
    files = [str(name) for name in failed.get("files") or [] if isinstance(name, str)][:_MAX_LISTED]
    try:
        count = int(failed.get("n") or len(files))
    except (TypeError, ValueError):
        count = len(files)
    return (count, files) if count > 0 else None


class InstalledCopiesDetector:
    """Installed copies behind their source (source install) or a failed plugin re-sync."""

    name = "installed_copies"
    catalog_ids = ("installed_copy_stale",)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc"})
    timeout_s = 0.8

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=("installed_copy_stale:cc:",))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        kind = await install_kind.detect("cc")
        # A source owner owns the global copies even when the plugin is enabled too.
        source_owned = (await asyncio.to_thread(main_chain_owner)).get("installed_by") == "source"
        if kind.kind == "cc-plugin" and not source_owned:
            failed = await asyncio.to_thread(plugin_sync_failure)
            if failed is None:
                return []
            count, files = failed
            digest = hashlib.sha256(f"{count}|{'|'.join(files)}".encode()).hexdigest()[:8]
            return [Finding(
                catalog_id="installed_copy_stale",
                key=f"installed_copy_stale:cc:plugin:{digest}",
                params={"n": count},
                variant="plugin_sync_failed",
            )]
        if not source_owned:
            return []
        diff = await asyncio.to_thread(compare_sync)
        if diff is None:
            raise NoDataError
        if diff.chain is not None:
            return [Finding(catalog_id="installed_copy_stale", key=diff.key, variant="chain_behind",
                            params={"n": diff.behind, "cur": diff.chain.current, "base": diff.chain.expected})]
        if not diff.stale:
            return []
        return [Finding(
            catalog_id="installed_copy_stale",
            key=diff.key,
            params={"n": len(diff.stale)},
        )]
