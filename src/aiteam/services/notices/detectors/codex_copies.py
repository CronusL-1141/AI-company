"""E13: read-only comparison of installed Codex copies with their adapter.

Like ``check_codex_installed_hooks.py``, the observer directory only accepts
the Codex adapter as its baseline, never the same-named Claude hook. The
install receipt identifies that baseline and distinguishes an old, untouched
copy from user edits. Missing evidence must not clear a persisted notice.

Role files (``<codex-home>/agents/*.toml``, task 0daeae48) follow the adapter's
own ownership rule: a role is the adapter's when the receipt's ``agents`` (or
``retired_agents``) records it; any other file under a role name is the user's
and is not reported, except that a shipped role missing altogether is, since an
update installs it. The agents folder is shared with the user's own roles, so a
role at or under a link below the Codex home (the file or the agents folder) or a
folder under a role name is the user's arrangement: skipped, never reported
missing, not no-data. Every hook copy and role file is judged by
``managed_paths.inspect`` and ``copy_state`` with the receipt's rule, the adapter's
own (design §10.4 B); one that cannot be determined (a read error, or larger than
any file the adapter writes) is the ``unknown`` variant, never hashed.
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

from aiteam.services import codex_receipt, managed_paths
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope

OBSERVER_DIRNAME = "ai-team-os-observer"
RECEIPT_NAME = ".aiteam-codex-install.json"
ADAPTER_PATH = Path("plugin/harness/codex/hooks")
AGENT_SOURCE = Path("plugin/harness/codex/agents")
AGENTS_DIRNAME = "agents"
_ROLE_RECORDS = ("agents", "retired_agents")
_MAX_JSON_BYTES = 256 * 1024
_MAX_SCRIPT_BYTES = 4 * 1024 * 1024


def codex_home() -> Path:
    """Match native utils/home-dir: explicit home is canonical, default is not.

    An explicit value is a literal path (no tilde expansion or trimming), must
    exist and must be a directory. Only the service's environment is consulted.
    """
    configured = os.environ.get("CODEX_HOME", "")
    if not configured:
        return Path.home() / ".codex"
    try:
        path = Path(configured).resolve(strict=True)
        if not path.is_dir():
            raise NoDataError
        return path
    except (OSError, RuntimeError, ValueError) as exc:
        raise NoDataError from exc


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
def _distributed_names(surface_path: Path, signature: tuple[int, ...]) -> frozenset[str]:
    """Read distribution declarations without executing the installation repo.

    ``_owned_names`` in scripts/codex_adapter.py distributes surface entry
    scripts, its companions and the two shared modules below. Unknown AST
    shapes are no-data; scanning arbitrary .py files is not an install plan.
    """
    try:
        tree = ast.parse(read_bounded(surface_path, _MAX_SCRIPT_BYTES))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                values[node.target.id] = node.value
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                values[node.targets[0].id] = node.value
        scripts_node = values["CODEX_HOOK_SCRIPTS"]
        if isinstance(scripts_node, (ast.Tuple, ast.List)):
            scripts = ast.literal_eval(scripts_node)
        else:
            # This expression derives the installed entries from the surface.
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
        companions = ast.literal_eval(values["CODEX_SUPPORT_MODULES"])
        if not isinstance(companions, (tuple, list)):
            raise NoDataError
        names = [*scripts, *companions, "hook_core.py", "user_notice.py"]
        if len(names) > 256 or any(
            not isinstance(name, str) or not name or Path(name).name != name or "\\" in name
            or Path(name).suffix not in {".py", ".sh"} for name in names
        ):
            raise NoDataError
    except (SyntaxError, ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise NoDataError from exc
    if file_signature(surface_path) != signature:
        raise NoDataError
    return frozenset(names)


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


def _installed_signature(home: Path, path: Path) -> tuple:
    """Cache identity of an installed hook or role; never raises (the judgment is ``_difference``'s)."""
    return managed_paths.signature(home, path)


def _role_signatures(home: Path, root: Path, receipt: dict) -> tuple[tuple[str, tuple[int, ...], tuple], ...]:
    """(name, source signature or (), installed signature) of every shipped or recorded role file."""
    source = root / AGENT_SOURCE
    try:
        shipped = {path.name for path in source.glob("*.toml")} if source.is_dir() else set()
    except OSError as exc:
        raise NoDataError from exc
    names = sorted(shipped.union(*(receipt.get(key, {}) for key in _ROLE_RECORDS)))
    return tuple((name, file_signature(source / name) if name in shipped else (),
                  _installed_signature(home, home / AGENTS_DIRNAME / name)) for name in names)


def _difference(home: Path, path: Path, label: str, recorded: str | None,
                expected: str | None) -> tuple[str, tuple[str, str, str]] | None:
    """(variant, row) for one installed hook or role by the receipt's rule (design §10.4 B), or None.

    ``expected``: the digest the adapter ships now, None when retired. A link is the
    user's and not reported; a file that cannot be determined is the ``unknown`` variant.
    """
    seen = managed_paths.inspect(home, path, limit=_MAX_SCRIPT_BYTES)
    state = managed_paths.copy_state(seen, owned={recorded, expected} - {None}, current=expected,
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


def _absent_retired(home: Path, installed: Path, names: list[str], source_names: frozenset[str]) -> set[str]:
    """Retired hook names with nothing installed (``inspect``: no link on the way, nothing there)."""
    return {name for name in names if name not in source_names
            and managed_paths.inspect(home, installed / name, limit=_MAX_SCRIPT_BYTES).kind == "absent"}


def _hook_differences(home: Path, source: Path, installed: Path, source_names: frozenset[str], receipt: dict,
                      signatures: tuple, missing_retired: set[str],
                      registered_retired: set[str]) -> list[tuple[str, tuple[str, str, str]]]:
    """(variant, row) for every observer hook copy that is not as the adapter would leave it."""
    known_hashes = {**receipt.get("retired_sha256", {}), **receipt["sha256"]}
    found = []
    for name, source_signature, _installed_signature in signatures:
        if name in source_names and not source_signature:
            seen = managed_paths.inspect(home, installed / name, limit=_MAX_SCRIPT_BYTES)
            actual = hashlib.sha256(seen.data).hexdigest() if seen.kind == "file" else seen.kind
            found.append(("source_missing", (name, actual, "source_missing")))
            continue
        if name in missing_retired:
            if name in registered_retired:
                found.append(("retired", (name, "still_registered", "removed")))
            continue
        expected = _digest(source / name) if name in source_names else None
        label = (installed / name).relative_to(home).as_posix()  # like a role's: the path below the Codex home
        hit = _difference(home, installed / name, label, known_hashes.get(name), expected)
        if hit is not None:
            found.append(hit)
    return found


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
        source_names = _distributed_names(surface_path, surface_signature)
        try:
            if not any(source.iterdir()):
                raise NoDataError
        except OSError as exc:
            raise NoDataError from exc
        known_names = set(receipt["files"]) | set(receipt.get("retired_files", []))
        names = sorted(source_names | known_names)

        def hook_signatures() -> tuple:
            return tuple((name, file_signature(source / name, missing_ok=True) if name in source_names else (),
                          _installed_signature(home, installed / name)) for name in names)

        signatures = hook_signatures()
        roles = _role_signatures(home, repo_root, receipt)
        missing_retired = _absent_retired(home, installed, names, source_names)
        manifest_signature = file_signature(home / "hooks.json") if missing_retired else None
        identity = (str(home), str(source), receipt_signature, surface_signature, manifest_signature, signatures,
                    roles)
        if self._cache is not None and self._cache[0] == identity:
            return list(self._cache[1])
        registered_retired = _registered_retired(home, missing_retired) if missing_retired else set()
        differences: dict[str, list[tuple[str, str, str]]] = {
            "": [], "missing": [], "modified": [], "unknown": [], "source_missing": [], "retired": [],
        }
        for variant, row in (_hook_differences(home, source, installed, source_names, receipt, signatures,
                                               missing_retired, registered_retired)
                             + _role_differences(home, repo_root, receipt, roles)):
            differences[variant].append(row)
        if (hook_signatures() != signatures or file_signature(installed / RECEIPT_NAME) != receipt_signature
                or file_signature(surface_path) != surface_signature
                or _role_signatures(home, repo_root, receipt) != roles
                or (missing_retired and file_signature(home / "hooks.json") != manifest_signature)):
            raise NoDataError  # never cache a partial update observed mid-copy
        hits = []
        for variant, rows in differences.items():
            if rows:
                payload = json.dumps([str(home), variant, rows], separators=(",", ":"))
                digest = hashlib.sha256(payload.encode()).hexdigest()[:8]
                params: dict[str, object] = {"n": len(rows)}
                if variant == "unknown":  # named one by one: nothing else tells the user which files these are
                    paths = [str(home / label) for label, _state, _wanted in rows]
                    params.update(file=paths[0], files="\n".join(paths))
                hits.append(Finding(catalog_id="codex_copy_stale", key=f"codex_copy_stale:{digest}",
                                    variant=variant, params=params))
        self._cache = identity, tuple(hits)
        return hits

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        return await asyncio.to_thread(self._inspect)
