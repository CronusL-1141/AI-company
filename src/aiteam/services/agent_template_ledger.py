"""The ledgers of installed copies, and which of them are the OS's own bytes.

Two ledgers, one rule. ``plugin/config/agent-template-ledger.json`` records the
sha256 of every version of every file ``plugin/agents`` ever shipped;
``plugin/config/asset-ledger.json`` does the same for the skills, commands and
``loop.md`` (keyed by the path under the Claude Code config folder,
``skills/<name>/SKILL.md``, ``commands/<name>.md``, ``loop.md``; design D6 of
docs/atomic-install-design.md). Each is split into ``active`` (still shipped) and
``retired``. An installed copy is the OS's to refresh or remove only when its bytes
are one of those versions; anything else under a shipped name is the user's
(edited, or their own file that happens to share the name) and is kept.

:func:`shipped_tree` is where a ``plugin/``-shaped tree keeps its template assets
and whether they are complete: every reader of shipped templates goes through it
(design §10.4 A; ``agent_template_registry.shipped`` picks the running package's
tree, the installers and E11 pass the tree they copy from).

Standard library only: the installer and uninstaller load this file by path,
before (or without) the aiteam package being importable, and then take the link
rule (``managed_paths``) from the hook folder of the same tree. The generator
(scripts/gen_agent_templates.py), the I36 check and ``os_health_check`` import it
as a module.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import Literal


def _sibling(relative: str, name: str) -> ModuleType:
    """A module of this tree by its path from here (this file itself was loaded by path, outside the package).

    The copy already loaded under ``name`` from that very file is reused (the hook
    version store loads the link rule under the same name), so an installer has one
    ``managed_paths`` and one ``LinkedPathError``; another file under that name is
    never taken for it.
    """
    path = (Path(__file__).parent / relative).resolve()
    module = sys.modules.get(name)
    if module is not None and Path(getattr(module, "__file__", "") or "").resolve() == path:
        return module
    key = name if module is None else f"_aiteam_{name}_{hashlib.sha256(str(path).encode()).hexdigest()[:8]}"
    module = sys.modules.get(key)
    if module is None:
        spec = importlib.util.spec_from_file_location(key, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return module


if __package__ == "aiteam.services":
    from aiteam.services import managed_paths
else:  # an installer loaded this file by path: the rule comes from the same tree
    managed_paths = _sibling("../hooks/managed_paths.py", "managed_paths")

LEDGER_IN_PLUGIN = Path("config") / "agent-template-ledger.json"  # inside the shipped plugin/ folder
LEDGER_RELATIVE = Path("plugin") / LEDGER_IN_PLUGIN                  # inside a source tree
# Retired templates' names (file stem -> canonical name), alias families and successors (checked by I36).
ALIASES_IN_PLUGIN = Path("config") / "agent-template-aliases.json"
COMMENT = ("生成文件，勿手改：python3 scripts/gen_agent_templates.py。plugin/agents 每个文件发布过的"
           "每个版本的 sha256；安装器据此判断已装副本是不是 OS 的原样字节。只增不删。")
# The skills, commands and loop.md (design D6): same shape, keyed by the path under the config folder.
ASSET_LEDGER_IN_PLUGIN = Path("config") / "asset-ledger.json"
ASSET_LEDGER_RELATIVE = Path("plugin") / ASSET_LEDGER_IN_PLUGIN
ASSET_COMMENT = ("生成文件，勿手改：python3 scripts/gen_agent_templates.py。plugin 下技能、命令与 loop.md "
                 "每个文件发布过的每个版本的 sha256，键是它装进 Claude Code 配置目录后的相对路径；"
                 "安装器与卸载器据此判断已装副本是不是 OS 的原样字节。只增不删。")
LOOP = "loop.md"
_HEX = re.compile(r"^[0-9a-f]{64}$")


class LedgerError(ValueError):
    """The ledger file is missing or malformed."""


@dataclass(frozen=True)
class Ledger:
    active: dict[str, tuple[str, ...]]
    retired: dict[str, tuple[str, ...]]

    def versions(self, name: str) -> tuple[str, ...]:
        """Every shipped version of the file ``name`` (``builder.md``), whichever group it is in."""
        return self.active.get(name) or self.retired.get(name) or ()

    def all_versions(self) -> dict[str, set[str]]:
        return {name: set(hashes) for group in (self.retired, self.active) for name, hashes in group.items()}


@dataclass(frozen=True)
class Shipped:
    """A ``plugin/``-shaped tree's template assets, and the one sentence if they are incomplete."""

    root: Path | None  # None: no tree at all
    problem: str = ""  # "" when complete; else the reason every reader reports

    def _at(self, relative: str | Path) -> Path:
        return (self.root or Path(os.devnull)) / relative  # without a root: a path that never exists

    @property
    def agents(self) -> Path:
        return self._at("agents")

    @property
    def templates(self) -> Path:
        return self._at("agent-templates")

    @property
    def ledger(self) -> Path:
        return self._at(LEDGER_IN_PLUGIN)

    @property
    def aliases(self) -> Path:
        return self._at(ALIASES_IN_PLUGIN)


def shipped_tree(root: Path) -> Shipped:
    """The template assets of the ``plugin/``-shaped tree at ``root``, checked against its files now.

    Complete when the ledger reads, every name in its active group is in ``agents/``
    and ``agent-templates/`` exists; otherwise the locations are still returned and
    ``problem`` says what is missing ("安装不完整").
    """
    tree = Shipped(root)
    try:
        ledger = load(tree.ledger)
    except LedgerError as exc:
        return Shipped(root, f"安装不完整（{root}）：{exc}")
    absent = sorted(name for name in ledger.active if not (tree.agents / name).is_file())
    if absent:
        return Shipped(root, f"安装不完整（{root}）：agents/ 缺 {', '.join(absent)}")
    return tree if tree.templates.is_dir() else Shipped(root, f"安装不完整（{root}）：缺 agent-templates/")


def content_sha256(data: bytes) -> str:
    """sha256 of a template's text with CRLF line endings made LF.

    Every hash the ledger records and every comparison against it goes through this:
    a checkout or copy that turned the line endings into CRLF (a Windows checkout)
    holds the same template, so an old version installed that way is still
    recognised as the OS's own and refreshed or retired, never kept as the user's.
    """
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def file_sha256(path: Path) -> str:
    return content_sha256(path.read_bytes())


def parse(text: str) -> Ledger:
    """A ledger from its JSON text; raise LedgerError when the shape is wrong."""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise LedgerError(f"账本不是合法 JSON（{exc}）") from None
    groups = {key: raw.get(key) if isinstance(raw, dict) else None for key in ("active", "retired")}
    if not all(isinstance(group, dict) for group in groups.values()):
        raise LedgerError("账本须有 active 与 retired 两个表")
    problems = [f"{key}.{name}: 须是非空、升序、无重复的 sha256 列表"
                for key, group in groups.items() for name, hashes in group.items()
                if not _hash_list(hashes)]
    if problems:
        raise LedgerError("；".join(problems))
    return Ledger({n: tuple(h) for n, h in groups["active"].items()},
                  {n: tuple(h) for n, h in groups["retired"].items()})


def _hash_list(hashes: object) -> bool:
    """A non-empty, sorted list of distinct sha256 strings (types checked before anything compares them)."""
    return (isinstance(hashes, list) and bool(hashes)
            and all(isinstance(h, str) and _HEX.match(h) for h in hashes) and hashes == sorted(set(hashes)))


def load(path: Path) -> Ledger:
    try:
        return parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise LedgerError(f"读不了账本 {path}（{exc}）") from None


def build(versions: dict[str, set[str]], shipped: set[str]) -> Ledger:
    """The ledger for ``versions`` ({file name: hashes}): names still shipped go to active."""
    return Ledger({n: tuple(sorted(versions[n])) for n in sorted(versions) if n in shipped},
                  {n: tuple(sorted(versions[n])) for n in sorted(versions) if n not in shipped})


def dumps(ledger: Ledger, comment: str = COMMENT) -> str:
    """Deterministic JSON text of ``ledger`` (the generator's output)."""
    document = {"_comment": comment,
                "active": {n: list(h) for n, h in ledger.active.items()},
                "retired": {n: list(h) for n, h in ledger.retired.items()}}
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


class CopyState(StrEnum):
    """Where one installed (or expected) template stands against the shipped set and the ledger."""

    CURRENT = "current"                    # same bytes as the shipped file
    STALE = "stale"                        # an older version the OS shipped: refresh it
    MODIFIED = "modified"                  # a shipped name, bytes the OS never shipped: the user's, kept
    MISSING = "missing"                    # shipped, not installed: install it
    RETIRED = "retired"                    # a retired template, bytes the OS shipped: remove it
    RETIRED_MODIFIED = "retired_modified"  # a retired name, bytes the OS never shipped: the user's, kept
    LINKED = "linked"                      # at or under a link below the config folder: the user's, skipped
    UNKNOWN = "unknown"                    # cannot be determined (a read error): left alone and named


# managed_paths.copy_state's answer, for a shipped name and for a retired one (design §10.4 B).
_STATES = {
    (True, "current"): CopyState.CURRENT, (True, "stale"): CopyState.STALE,
    (True, "users"): CopyState.MODIFIED, (True, "missing"): CopyState.MISSING,
    (False, "stale"): CopyState.RETIRED, (False, "users"): CopyState.RETIRED_MODIFIED,
}
REMOVABLE = frozenset({CopyState.CURRENT, CopyState.STALE, CopyState.RETIRED})
_COPY_ACTIONS: dict[CopyState, Literal["write", "remove"]] = {
    CopyState.MISSING: "write",
    CopyState.STALE: "write",
    CopyState.RETIRED: "remove",
}


@dataclass(frozen=True)
class InstalledCopy:
    name: str
    state: CopyState
    installed: Path
    shipped: Path | None
    link: Path | None = None  # for LINKED: the level that is a link (the file itself, or a folder above it)
    original: bytes | None = field(default=None, repr=False, compare=False)  # bytes to replace or remove

    @property
    def removable(self) -> bool:
        """The OS may delete this copy: a plain file holding bytes the ledger lists."""
        return self.state in REMOVABLE


def shipped_assets(plugin: Path) -> dict[str, Path]:
    """{path under the config folder: source file} of the skills, commands and loop.md a ``plugin/`` tree ships."""
    found: dict[str, Path] = {}
    skills = plugin / "skills"
    for path in sorted(skills.rglob("*")) if skills.is_dir() else ():
        if path.is_file() and "__pycache__" not in path.parts:
            found[f"skills/{path.relative_to(skills).as_posix()}"] = path
    for path in sorted((plugin / "commands").glob("*.md")):
        found[f"commands/{path.name}"] = path
    if (plugin / LOOP).is_file():
        found[LOOP] = plugin / LOOP
    return found


def _relative_path(relative: str) -> Path | None:
    path = Path(relative)
    if (not path.parts or path.anchor or path.as_posix() != relative or ".." in path.parts
            or any(char in relative for char in ("\\", ":", "\0"))):
        return None
    return path


def install_asset_group(relative: str) -> str | None:
    """The family of a canonical config-relative POSIX asset path, or None for other paths."""
    path = _relative_path(relative)
    if path is None:
        return None
    if relative == LOOP:
        return LOOP
    if len(path.parts) < 2:
        return None
    group = path.parts[0]
    if group == "skills" or (group in ("agents", "commands") and len(path.parts) == 2
                             and path.name.lower().endswith(".md")):
        return group
    return None


def _load_for_install(path: Path) -> tuple[Ledger, LedgerError | None]:
    try:
        return load(path), None
    except LedgerError as exc:
        return Ledger({}, {}), exc


def classify_install_templates(
    config: Path, plugin: Path, *, known: Mapping[str, str] | None = None
) -> tuple[list[InstalledCopy], LedgerError | None]:
    """Template copies against this plugin, and the warning when only missing files can be installed.

    ``known`` optionally records exact last-written SHA-256 digests by config-relative POSIX path.
    """
    tree = Shipped(plugin)
    ledger, warning = _load_for_install(tree.ledger)
    if warning is not None:
        known = None
    known_templates = {name.removeprefix("agents/"): digest for name, digest in (known or {}).items()
                       if install_asset_group(name) == "agents"}
    return classify(config / "agents", tree.agents, ledger, root=config, known=known_templates), warning


def classify_install_assets(
    config: Path, plugin: Path, *, known: Mapping[str, str] | None = None
) -> tuple[list[InstalledCopy], LedgerError | None]:
    """Fixed-path asset copies against this plugin, and the warning when only missing files can be installed.

    ``known`` has the same meaning as for :func:`classify_install_templates`.
    """
    ledger, warning = _load_for_install(plugin / ASSET_LEDGER_IN_PLUGIN)
    if warning is not None:
        known = None
    known_assets = {name: digest for name, digest in (known or {}).items()
                    if install_asset_group(name) in ("skills", "commands", LOOP)}
    return classify_assets(config, plugin, ledger, known=known_assets), warning


def classify(installed_dir: Path, shipped_dir: Path, ledger: Ledger, *, root: Path,
             known: Mapping[str, str] | None = None) -> list[InstalledCopy]:
    """Every shipped agent template and every installed file under a ledger name, with its state.

    ``root`` is the config folder ``installed_dir`` belongs to (it may itself be a
    link). See :func:`classify_paths`.
    """
    return classify_paths(installed_dir, {path.name: path for path in sorted(shipped_dir.glob("*.md"))}, ledger,
                          root=root, known=known)


def classify_assets(config: Path, plugin: Path, ledger: Ledger, *,
                    known: Mapping[str, str] | None = None) -> list[InstalledCopy]:
    """The skills, commands and loop.md of the ``plugin/`` tree against the config folder, by the asset ledger."""
    return classify_paths(config, shipped_assets(plugin), ledger, root=config, known=known)


def classify_paths(base: Path, shipped: dict[str, Path], ledger: Ledger, *, root: Path,
                   known: Mapping[str, str] | None = None) -> list[InstalledCopy]:
    """Every shipped file (relative path under ``base``: its source) and every retired one present, with its state.

    Each path is judged by ``managed_paths.inspect`` and ``copy_state`` with the
    ledger's rule, and never follows a link at the installed path. A receipt digest
    in ``known`` (relative to ``base``) takes precedence for that name. An installed
    name absent from the shipped set counts as retired when the ledger or receipt
    knows it. It is listed only when something is there.
    """
    copies: list[InstalledCopy] = []
    known = known or {}
    retired = (ledger.retired.keys() | known.keys()) - shipped.keys()
    for name in [*shipped, *sorted(retired)]:
        relative = _relative_path(name)
        if relative is None:
            continue
        source = shipped.get(name)
        installed = base / relative
        seen = managed_paths.inspect(root, installed)
        if source is None and not seen.present:
            continue
        current = content_sha256(source.read_bytes()) if source is not None else None
        owned = ledger.versions(name)
        if name in known and seen.kind == "file":
            owned = (content_sha256(seen.data),) if hashlib.sha256(seen.data).hexdigest() == known[name] else ()
        state = managed_paths.copy_state(seen, owned=owned, current=current, digest=content_sha256)
        mapped = _STATES.get((source is not None, state)) or CopyState(state)  # linked and unknown as they are
        original = seen.data if mapped in (CopyState.STALE, CopyState.RETIRED) else None
        copies.append(InstalledCopy(name, mapped, installed, source, seen.link, original))
    return copies


def copy_action(copy: InstalledCopy) -> Literal["write", "remove"] | None:
    """The install/update action for a classified copy. None keeps the existing path."""
    return _COPY_ACTIONS.get(copy.state)


def publish_asset(config: Path, target: Path, content: Path | bytes | None, *, mode: int | None = None) -> None:
    """Copy a shipped file with its metadata, write captured bytes, or remove a fixed-path asset."""
    relative = target.relative_to(config)
    group = install_asset_group(relative.as_posix())
    if group is None:
        raise ValueError(f"{target} is not an install asset under {config}")
    if isinstance(content, Path):
        managed_paths.copy_file(config, content, target)
    elif content is not None:
        managed_paths.check(config, target)
        managed_paths.write_bytes(config, target, content, mode=mode)
    else:
        managed_paths.unlink(config, target)
        if group == "skills":
            for parent in relative.parents[:-2]:
                managed_paths.remove_empty_dir(config, config / parent)


def apply_copies(config: Path, copies: list[InstalledCopy]) -> None:
    """Apply the classified changes, copying source files with their original metadata."""
    for copy in copies:
        action = copy_action(copy)
        if action == "write":
            assert copy.shipped is not None
            publish_asset(config, copy.installed, copy.shipped)
        elif action == "remove":
            publish_asset(config, copy.installed, None)


def _linked_line(link: Path, count: int, noun: str) -> str:
    return (f"{link} is your own link ({managed_paths.describe_link(link)}): {count} {noun} at or under "
            "it were not installed, refreshed or removed. To have them managed, replace the link with a real "
            "folder or file and run the installer again, or copy the files you want there yourself")


def kept_lines(copies: list[InstalledCopy], noun: str = "agent template(s)") -> list[tuple[str, str]]:
    """(tag, text) for every copy the installers leave alone: one line per link, one per other file."""
    lines = [("SKIP", _linked_line(link, len(paths), noun)) for link, paths in managed_paths.group_links(
        (copy.installed, copy.link) for copy in copies if copy.state is CopyState.LINKED).items()]
    reasons = {CopyState.MODIFIED: "not a version the OS shipped (edited, a folder, or your own file with this "
                                   "name), left as it is",
               CopyState.RETIRED_MODIFIED: "a retired name with bytes the OS never shipped, left as it is",
               CopyState.UNKNOWN: "cannot be read, so it is left as it is; fix its permissions and run again"}
    return lines + [("KEEP", f"{copy.installed}: {reasons[copy.state]}") for copy in copies if copy.state in reasons]


def counts(copies: list[InstalledCopy]) -> dict[str, int]:
    return {state.value: sum(1 for c in copies if c.state is state) for state in CopyState}
