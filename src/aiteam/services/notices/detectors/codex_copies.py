"""E13: read-only comparison of the installed Codex observer with its adapter.

The observer folder (``<codex-home>/hooks/ai-team-os-observer/``) holds version
folders, ``CURRENT`` and one entry stub per registered entry
(docs/atomic-install-design.md §3.2, §3.6). It is compared with the adapter tree the
install receipt names, in two parts (§3.10):

* The hook chain. ``hook_versions.current`` is the one judge of which version
  ``CURRENT`` names and of what in that version folder differs from its manifest;
  E13 compares that name with the release the source tree describes
  (``hook_versions.Release`` over the files the adapter distributes, versioned by
  the tree's ``pyproject.toml``) and maps the problems it reports to variants. A
  folder never switched to versions, or another name, is behind (variant "").
* The entry stubs at the root, by the receipt's rule (design §10.4 B): the bytes
  the receipt recorded and every stub the stub ledger lists are the adapter's, and
  the source tree's ``entry_stub.py`` is current. A name the adapter stopped
  shipping keeps its stub and registration: it is reported as retired.

A source tree without ``entry_stub.py`` predates version folders (its adapter
installs flat, which neither part can judge): no data.

Like ``check_codex_installed_hooks.py``, only the adapter is the baseline, never
the same-named Claude hook. Missing evidence must not clear a persisted notice.

Role files (``<codex-home>/agents/*.toml``, task 0daeae48) follow the adapter's
own ownership rule: a role is the adapter's when the receipt's ``agents`` (or
``retired_agents``) records it; any other file under a role name is the user's
and is not reported, except that a shipped role missing altogether is, since an
update installs it. The agents folder is shared with the user's own roles, so a
role at or under a link below the Codex home (the file or the agents folder) or a
folder under a role name is the user's arrangement: skipped, never reported
missing, not no-data. Every stub and role file is judged by
``managed_paths.inspect`` and ``copy_state`` with the receipt's rule, the adapter's
own; one that cannot be determined (a read error, or larger than any file the
adapter writes) is the ``unknown`` variant, never hashed.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import re
import shlex
import stat
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from aiteam import paths
from aiteam.hooks import hook_versions
from aiteam.services import codex_receipt, codex_release, managed_paths
from aiteam.services.codex_home import configured_codex_home
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope

OBSERVER_DIRNAME = "ai-team-os-observer"
RECEIPT_NAME = ".aiteam-codex-install.json"
ADAPTER_PATH = Path("plugin/harness/codex/hooks")
STUB_SOURCE = Path("src/aiteam/hooks") / hook_versions.STUB_SOURCE
AGENT_SOURCE = Path("plugin/harness/codex/agents")
AGENTS_DIRNAME = "agents"
_ROLE_RECORDS = ("agents", "retired_agents")
_MAX_JSON_BYTES = 256 * 1024
_MAX_SCRIPT_BYTES = 4 * 1024 * 1024


def codex_home() -> Path:
    """The home aiteam.paths resolves, keyed the way native Codex keys it.

    Native keeps the default home as spelled and canonicalizes a configured one,
    even one that names the default location (a link there becomes its target).
    So a configured home must exist and be a directory and is returned resolved.
    A home that cannot be resolved at all (a "~user" naming no user) is NoDataError.
    """
    try:
        home = paths.codex_home()
        if configured_codex_home() is None:
            return home
        resolved = home.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise NoDataError from exc
    if not resolved.is_dir():
        raise NoDataError
    return resolved


def file_signature(path: Path, *, missing_ok: bool = False) -> tuple[int, ...]:
    """Cheap cache identity of a file this detector reads, including ctime to detect equal-size/mtime edits.

    Reads may follow a link (design §10.4 B, the general rule): a receipt, hooks.json or
    source file that is the user's link is identified, and then read, through it.
    """
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        if missing_ok:
            return ()
        raise NoDataError from exc
    except OSError as exc:
        raise NoDataError from exc
    if not stat.S_ISREG(info.st_mode):
        raise NoDataError  # a folder (or anything else) where a file is read: nothing to diagnose
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def read_bounded(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise NoDataError from exc
    if len(raw) > limit:
        raise NoDataError
    return raw


def _digest(path: Path) -> str:
    return hashlib.sha256(read_bounded(path, _MAX_SCRIPT_BYTES)).hexdigest()


@lru_cache(maxsize=8)
def _receipt_at(path: Path, signature: tuple[int, ...]) -> dict:
    """The receipt at ``path``; no data when there is none or it cannot be used (``codex_receipt.parse``).

    The adapter maps the same answer to "no receipt": nothing is the adapter's, so its
    status proves no copy and judges none behind; E13 has nothing to compare against
    (the receipt also names the source tree) and reports no data.
    """
    receipt, problem = codex_receipt.parse(read_bounded(path, codex_receipt.MAX_BYTES + 1))
    if problem or file_signature(path) != signature:
        raise NoDataError
    return receipt


def read_receipt(home: Path) -> dict:
    """Validated installer receipt; called only from IO worker threads."""
    path = home / "hooks" / OBSERVER_DIRNAME / RECEIPT_NAME
    return _receipt_at(path, file_signature(path))


@lru_cache(maxsize=8)
def _distribution(surface_path: Path, signature: tuple[int, ...]) -> tuple[tuple[str, ...], frozenset[str]]:
    """(the entries, every file of one version folder) the adapter distributes, read without executing the repo.

    ``_hook_files`` in scripts/codex_adapter.py: the surface's entry scripts, its
    companions and the two shared modules below; the entries get a stub at the root.
    Unknown AST shapes are no-data; scanning arbitrary .py files is not an install plan.
    """
    try:
        tree = ast.parse(read_bounded(surface_path, _MAX_SCRIPT_BYTES))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                values[node.target.id] = node.value
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                values[node.targets[0].id] = node.value
        scripts = _entry_scripts(values)
        companions = ast.literal_eval(values["CODEX_SUPPORT_MODULES"])
        if not isinstance(companions, (tuple, list)):
            raise NoDataError
        names = [*scripts, *companions, *codex_release.SHARED_MODULES]
        if len(names) > 256 or any(
            not isinstance(name, str) or not name or Path(name).name != name or "\\" in name
            or Path(name).suffix not in {".py", ".sh"} for name in names
        ):
            raise NoDataError
    except (SyntaxError, ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise NoDataError from exc
    if file_signature(surface_path) != signature:
        raise NoDataError
    return tuple(dict.fromkeys(scripts)), frozenset(names)


def _entry_scripts(values: dict[str, ast.expr]) -> list:
    """CODEX_HOOK_SCRIPTS: a literal, or the one derivation from CODEX_HOOK_SURFACE the surface uses."""
    scripts_node = values["CODEX_HOOK_SCRIPTS"]
    if isinstance(scripts_node, (ast.Tuple, ast.List)):
        return ast.literal_eval(scripts_node)
    # An arbitrary call/expression must never be evaluated or guessed.
    expected = ast.parse(
        "tuple(dict.fromkeys(script for _e, _m, _k, entries in CODEX_HOOK_SURFACE "
        "for script, _a, _t, _l in entries))", mode="eval",
    ).body
    if ast.dump(scripts_node) != ast.dump(expected):
        raise NoDataError
    rows = values["CODEX_HOOK_SURFACE"]
    if not isinstance(rows, (ast.List, ast.Tuple)):
        raise NoDataError
    scripts = []
    for row in rows.elts:
        if not isinstance(row, (ast.List, ast.Tuple)) or len(row.elts) != 4:
            raise NoDataError
        entries = row.elts[3]
        if not isinstance(entries, (ast.List, ast.Tuple)):
            raise NoDataError
        for entry in entries.elts:
            if not isinstance(entry, (ast.List, ast.Tuple)) or len(entry.elts) != 4:
                raise NoDataError
            scripts.append(ast.literal_eval(entry.elts[0]))
    return scripts


def _registered_retired(home: Path, names: set[str]) -> set[str]:
    """Prove which missing retired scripts still have a registration.

    Only a readable manifest and an understood command can prove cleanup.
    The runtime import shares E16's ownership parser without a startup cycle.
    """
    from aiteam.services.notices.detectors.codex_trust import UnsupportedDeclarationError, _owned

    try:
        document = json.loads(read_bounded(home / "hooks.json", _MAX_JSON_BYTES))
    except (ValueError, UnicodeError) as exc:
        raise NoDataError from exc
    if not isinstance(document, dict) or not isinstance(document.get("hooks"), dict):
        raise NoDataError
    registered = set()
    installed = home / "hooks" / OBSERVER_DIRNAME
    for groups in document["hooks"].values():
        if not isinstance(groups, list):
            raise NoDataError
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise NoDataError
            for handler in group["hooks"]:
                if not isinstance(handler, dict):
                    raise NoDataError
                command = (handler.get("commandWindows", handler.get("command_windows", handler.get("command")))
                           if os.name == "nt" else handler.get("command"))
                if not isinstance(command, str) or not any(name in command for name in names):
                    continue
                try:
                    parts = shlex.split(command, posix=os.name != "nt")
                    if not _owned(command, installed):
                        operand = (parts[1] if len(parts) > 1 and re.fullmatch(
                            r"python(?:[0-9]+(?:\.[0-9]+)*)?", Path(parts[0]).name,
                        ) else parts[0] if parts else "")
                        if operand and not Path(operand).is_absolute() and Path(operand).name in names:
                            raise NoDataError  # relative execution cannot prove this registration was cleaned up
                        continue
                    # _owned has established a simple direct script or Python
                    # script operand, not a path hidden in arbitrary arguments.
                    script = parts[0] if Path(parts[0]).suffix in {".py", ".sh"} else parts[1]
                except (UnsupportedDeclarationError, ValueError, IndexError) as exc:
                    raise NoDataError from exc
                if Path(script).name in names:
                    registered.add(Path(script).name)
    return registered


def _role_signatures(home: Path, root: Path, receipt: dict) -> tuple[tuple[str, tuple[int, ...], tuple], ...]:
    """(name, source signature or (), installed signature) of every shipped or recorded role file."""
    source = root / AGENT_SOURCE
    try:
        shipped = {path.name for path in source.glob("*.toml")} if source.is_dir() else set()
    except OSError as exc:
        raise NoDataError from exc
    names = sorted(shipped.union(*(receipt.get(key, {}) for key in _ROLE_RECORDS)))
    return tuple((name, file_signature(source / name) if name in shipped else (),
                  managed_paths.signature(home, home / AGENTS_DIRNAME / name)) for name in names)


def _chain_signature(home: Path, installed: Path) -> tuple:
    """Cache identity of CURRENT and of everything in the version folder it names; never raises.

    The judgment is ``hook_versions.current``'s; this only keys the cache on what it reads.
    """
    name, _problem = hook_versions.read_current(home, installed)
    identity: list = [managed_paths.signature(home, installed / hook_versions.CURRENT)]
    if name is not None:
        folder = installed / hook_versions.VERSIONS / name
        identity.append(managed_paths.signature(home, folder))
        if managed_paths.inspect(home, folder).kind == "other":
            try:
                inside = sorted(folder.iterdir())
            except OSError:
                inside = []
            identity += [(path.name, managed_paths.signature(home, path)) for path in inside]
    return tuple(identity)


class _Evidence(NamedTuple):
    """Everything one comparison reads besides the receipt and the surface: its cache identity."""

    stub: tuple[int, ...]       # the source tree's entry_stub.py
    project: tuple[int, ...]    # its pyproject.toml, () when there is none
    hooks: tuple                # (name, source signature or (), installed root file signature)
    chain: tuple                # CURRENT and the version folder it names
    roles: tuple


def _evidence(home: Path, installed: Path, repo_root: Path, declared: frozenset[str], names: list[str],
              receipt: dict) -> _Evidence:
    source = repo_root / ADAPTER_PATH
    return _Evidence(
        file_signature(repo_root / STUB_SOURCE), file_signature(repo_root / codex_release.PROJECT, missing_ok=True),
        tuple((name, file_signature(source / name, missing_ok=True) if name in declared else (),
               managed_paths.signature(home, installed / name)) for name in names),
        _chain_signature(home, installed), _role_signatures(home, repo_root, receipt))


def _project_version(path: Path) -> str:
    """The version the adapter names a release by (``codex_release.project_version``); "" without one."""
    try:
        return codex_release.project_version(read_bounded(path, _MAX_SCRIPT_BYTES).decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise NoDataError from exc


def _release_name(repo_root: Path, entries: tuple[str, ...], evidence: _Evidence) -> str:
    """The version folder the adapter would install from ``repo_root`` (``hook_versions.Release``'s name).

    Over the declared files the tree has: one it lacks is reported as source_missing,
    and a release without it is another name, so the chain reads as behind.
    """
    source = repo_root / ADAPTER_PATH
    files = {name: read_bounded(source / name, _MAX_SCRIPT_BYTES)
             for name, source_signature, _installed in evidence.hooks if source_signature}
    version = _project_version(repo_root / codex_release.PROJECT) if evidence.project else ""
    return hook_versions.Release(version or "unknown", files, tuple(name for name in entries if name in files)).name


def _variant(problem: hook_versions.Note) -> str:
    """The E13 variant of one problem ``hook_versions.current`` reported.

    Missing (a file, a manifest, or the whole folder CURRENT names) is ``missing``: an
    update writes it again. Unreadable is ``unknown``. Anything else (other bytes, a
    link or a folder where a file belongs, an unusable manifest, a CURRENT that names
    nothing usable) is ``modified``: the update refuses it, so it needs a look first.
    """
    return problem.state if problem.state in ("missing", "unknown") else "modified"


def _chain_rows(home: Path, installed: Path, status: hook_versions.Status,
                expected: str) -> list[tuple[str, tuple[str, str, str]]]:
    """(variant, row) for the hook chain, from what ``hook_versions.current`` reported and the release's name."""
    label = (installed / hook_versions.CURRENT).relative_to(home).as_posix()
    if status.layout == "linked":
        return []  # the user's arrangement, like a linked copy
    if status.layout in ("flat", "absent"):  # never switched to versions: behind; nothing there: missing
        return [("" if status.layout == "flat" else "missing", (label, status.layout, expected))]
    rows = [("", (label, status.name, expected))] if status.name is not None and status.name != expected else []
    for problem in status.problems:
        if problem.path.parent != installed or problem.path.name == hook_versions.CURRENT:  # stubs: _hook_rows
            rows.append((_variant(problem), (problem.path.relative_to(home).as_posix(), problem.reason,
                                             status.name or "")))
    return rows


def _difference(home: Path, path: Path, label: str, recorded: str | None, expected: str | None,
                also_owned: frozenset[str] = frozenset()) -> tuple[str, tuple[str, str, str]] | None:
    """(variant, row) for one stub or role by the receipt's rule (design §10.4 B), or None.

    ``expected``: the digest the adapter ships now, None when retired; ``also_owned``:
    other bytes that are the adapter's under this name (every stub the ledger lists).
    A link is the user's and not reported; a file that cannot be determined is the
    ``unknown`` variant.
    """
    seen = managed_paths.inspect(home, path, limit=_MAX_SCRIPT_BYTES)
    state = managed_paths.copy_state(seen, owned={recorded, expected, *also_owned} - {None}, current=expected,
                                     digest=lambda data: hashlib.sha256(data).hexdigest())
    wanted = expected or "removed"
    if state in ("linked", "current") or (state == "missing" and expected is None):
        return None
    if state in ("missing", "unknown"):
        return state, (label, state, wanted)
    actual = hashlib.sha256(seen.data).hexdigest() if seen.kind == "file" else seen.kind
    if state == "users":
        return "modified", (label, actual, wanted)
    return ("" if expected else "retired"), (label, actual, wanted)


def _role_differences(home: Path, root: Path, receipt: dict,
                      signatures: tuple[tuple[str, tuple[int, ...], tuple], ...],
                      ) -> list[tuple[str, tuple[str, str, str]]]:
    """(variant, row) for every role file that is not as the adapter would leave it."""
    recorded = {**receipt.get("retired_agents", {}), **receipt.get("agents", {})}
    found = []
    for name, source_signature, _installed in signatures:
        expected = _digest(root / AGENT_SOURCE / name) if source_signature else None
        hit = _difference(home, home / AGENTS_DIRNAME / name, f"{AGENTS_DIRNAME}/{name}", recorded.get(name),
                          expected)
        if hit is not None and (name in recorded or hit[0] == "missing"):  # an unrecorded file is the user's
            found.append(hit)
    return found


def _absent_retired(home: Path, installed: Path, names: list[str], declared: frozenset[str]) -> set[str]:
    """Retired hook names with nothing installed (``inspect``: no link on the way, nothing there)."""
    return {name for name in names if name not in declared
            and managed_paths.inspect(home, installed / name, limit=_MAX_SCRIPT_BYTES).kind == "absent"}


def _hook_rows(home: Path, installed: Path, entries: tuple[str, ...], declared: frozenset[str], receipt: dict,
               evidence: _Evidence, stub: str, missing_retired: set[str],
               registered_retired: set[str]) -> list[tuple[str, tuple[str, str, str]]]:
    """(variant, row) for every root file the adapter ships or recorded: the entry stubs, retired names, sources.

    A declared module is not at the root (it lives in the version folders, judged
    with the chain), so only its missing source is reported here.
    """
    recorded = {**receipt.get("retired_sha256", {}), **receipt["sha256"]}
    found = []
    for name, source_signature, _installed in evidence.hooks:
        if name in declared and not source_signature:
            seen = managed_paths.inspect(home, installed / name, limit=_MAX_SCRIPT_BYTES)
            actual = hashlib.sha256(seen.data).hexdigest() if seen.kind == "file" else seen.kind
            found.append(("source_missing", (name, actual, "source_missing")))
        elif name in missing_retired:
            if name in registered_retired:
                found.append(("retired", (name, "still_registered", "removed")))
        elif name in entries or name not in declared:
            label = (installed / name).relative_to(home).as_posix()  # like a role's: the path below the Codex home
            hit = _difference(home, installed / name, label, recorded.get(name), stub if name in entries else None,
                              also_owned=hook_versions.STUB_SHA256)
            if hit is not None:
                found.append(hit)
    return found


def _findings(home: Path, rows: list[tuple[str, tuple[str, str, str]]]) -> list[Finding]:
    """One finding per variant, keyed by its rows: a different set of differences is a new notice."""
    grouped: dict[str, list[tuple[str, str, str]]] = {
        "": [], "missing": [], "modified": [], "unknown": [], "source_missing": [], "retired": [],
    }
    for variant, row in rows:
        grouped[variant].append(row)
    hits = []
    for variant, found in grouped.items():
        if found:
            payload = json.dumps([str(home), variant, found], separators=(",", ":"))
            digest = hashlib.sha256(payload.encode()).hexdigest()[:8]
            params: dict[str, object] = {"n": len(found)}
            if variant == "unknown":  # named one by one: nothing else tells the user which files these are
                paths = [str(home / label) for label, _state, _wanted in found]
                params.update(file=paths[0], files="\n".join(paths))
            hits.append(Finding(catalog_id="codex_copy_stale", key=f"codex_copy_stale:{digest}",
                                variant=variant, params=params))
    return hits


class CodexCopiesDetector:
    name = "codex_copies"
    catalog_ids = ("codex_copy_stale",)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def __init__(self) -> None:
        self._cache: tuple[object, tuple[Finding, ...]] | None = None

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=("codex_copy_stale:",))

    def _inspect(self) -> list[Finding]:
        home = codex_home()
        installed = home / "hooks" / OBSERVER_DIRNAME
        # One signature both reads the receipt and keys the cache: a receipt replaced after
        # the read fails the final check below instead of caching old results as current.
        receipt_signature = file_signature(installed / RECEIPT_NAME)
        receipt = _receipt_at(installed / RECEIPT_NAME, receipt_signature)
        root = receipt.get("repo_root")
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise NoDataError
        repo_root = Path(root)
        source = repo_root / ADAPTER_PATH
        surface_path = source.parent / "surface.py"
        surface_signature = file_signature(surface_path)
        entries, declared = _distribution(surface_path, surface_signature)
        try:
            if not any(source.iterdir()):
                raise NoDataError
        except OSError as exc:
            raise NoDataError from exc
        names = sorted(declared | set(receipt["files"]) | set(receipt.get("retired_files", [])))
        evidence = _evidence(home, installed, repo_root, declared, names, receipt)
        missing_retired = _absent_retired(home, installed, names, declared)
        manifest_signature = file_signature(home / "hooks.json") if missing_retired else None
        identity = (str(home), str(source), receipt_signature, surface_signature, manifest_signature, evidence)
        if self._cache is not None and self._cache[0] == identity:
            return list(self._cache[1])
        registered_retired = _registered_retired(home, missing_retired) if missing_retired else set()
        status = hook_versions.current(home, installed, known=names)
        rows = [*_chain_rows(home, installed, status, _release_name(repo_root, entries, evidence)),
                *_hook_rows(home, installed, entries, declared, receipt, evidence, _digest(repo_root / STUB_SOURCE),
                            missing_retired, registered_retired),
                *_role_differences(home, repo_root, receipt, evidence.roles)]
        if (_evidence(home, installed, repo_root, declared, names, receipt) != evidence
                or file_signature(installed / RECEIPT_NAME) != receipt_signature
                or file_signature(surface_path) != surface_signature
                or (missing_retired and file_signature(home / "hooks.json") != manifest_signature)):
            raise NoDataError  # never cache a partial update observed mid-copy
        hits = _findings(home, rows)
        self._cache = identity, tuple(hits)
        return hits

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        return await asyncio.to_thread(self._inspect)
