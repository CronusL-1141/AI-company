"""Conversation-authorised writes to the user's configuration (docs/user-notice-design.md §5.9).

When a user says an action phrase ("sync OS install"), the model does not edit
files itself. It calls ``os_config_change`` twice:

1. **Preview** (no token): the exact list of files, the action on each and
   their sha256 before and after, the baseline (tree, branch, version) and a
   ``confirm_token``. The token is an HMAC over the preview under a random key
   held by this process, valid for 10 minutes.
2. **Apply** (token + the user's own words): the preview is computed again; if
   anything changed the token no longer matches and the write is refused.
   Otherwise every existing file is backed up next to itself
   (``<file>.bak-aiteam-<UTC time>``) and then replaced, both through
   ``services.managed_paths``: a target at or under a link by then (its folder
   included) is never backed up, replaced or written through, and the apply stops
   there. Each target carries its managed root and the identity of every level
   from it, so the token also covers a folder moved away and linked back.

The caller records a ``decision.user_config_write`` event with the data
:func:`apply` returns (through the API, or the local record file when the API
is down; both import by the same record uuid).

Changes are registered in :data:`CHANGES`. ``update_codex_adapter`` has a
reserved slot (:data:`RESERVED`) that the Codex batch fills.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from aiteam.services import managed_paths

TOKEN_TTL_S = 600
MAX_QUOTE_CHARS = 1000
_KEY = secrets.token_bytes(32)


class ConfigChangeError(Exception):
    """A preview or apply that cannot go ahead; the message says why.

    ``partial`` is set when an apply failed after it started writing: the event
    data of what was done (``status`` partial, the targets already written with
    their backups, the target that failed). The caller records it like a
    completed write, because the user's files did change.
    """

    def __init__(self, message: str, *, partial: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.partial = partial


@dataclass(frozen=True)
class Target:
    """One file a change writes."""

    path: str
    action: str  # "write" (replace existing) / "create"
    before_sha256: str
    after_sha256: str
    summary: str
    source: str = ""
    root: str = ""           # the managed folder the write stays inside (managed_paths)
    path_identity: str = ""  # digest of managed_paths.chain_identity(root, path) at planning time
    backup: bool = True      # back the existing file up before writing (not a hook chain's CURRENT)


@dataclass(frozen=True)
class Plan:
    """Everything a preview shows, and everything the token covers."""

    change: str
    targets: tuple[Target, ...]
    baseline: dict[str, str] = field(default_factory=dict)
    notice_key: str = ""
    summary: str = ""
    warnings: tuple[str, ...] = ()
    # Copies left alone, the user's (at or under a link, or their own file): {path, link ("" for a file), reason}.
    skipped: tuple[dict[str, str], ...] = ()
    # The executor's own preview, handed back to ``apply_plan`` (for example the
    # Codex adapter's preview dict, which it compares again before writing).
    payload: dict[str, Any] = field(default_factory=dict)

    def canonical(self) -> bytes:
        body = {
            "change": self.change,
            "targets": [asdict(target) for target in self.targets],
            "baseline": self.baseline,
            "notice_key": self.notice_key,
            "skipped": list(self.skipped),
            "payload": self.payload,
        }
        return json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class ChangeSpec:
    """A registered change: how to plan it, and how to write it.

    Either ``write`` (this module backs up and writes one target at a time) or
    ``apply_plan`` (the executor owns its whole write set and the backups, and
    returns ``{"targets": [{path, action, before_sha256, after_sha256, backup}], ...}``).
    Token, user quote and the consent event stay here either way. ``plan``,
    ``write`` and ``apply_plan`` may block (files, subprocesses): the MCP tool
    runs them in a worker thread.
    """

    name: str
    description: str
    plan: Callable[[], Plan]
    write: Callable[[Target], None] | None = None
    apply_plan: Callable[[Plan], dict[str, Any]] | None = None


def sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def path_identity(root: Path, path: Path) -> str:
    """Digest of the identity of every level from ``root`` to ``path`` (managed_paths.chain_identity)."""
    return hashlib.sha256(repr(managed_paths.chain_identity(root, path)).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# sync_installed_copies (E11)
# ---------------------------------------------------------------------------


def _plan_sync_installed_copies() -> Plan:
    """The copies to replace in this process's own config folder.

    Never in a folder a request named (aiteam.api.cc_config_scope binds one in the
    API for reading): a write goes where this process itself runs, which for a
    Claude Code session's MCP server is that session's folder.
    """
    from aiteam.paths import bind_cc_config_dir, unbind_cc_config_dir

    token = bind_cc_config_dir(None)
    try:
        return _plan_own_installed_copies()
    finally:
        unbind_cc_config_dir(token)


def _plan_own_installed_copies() -> Plan:
    from aiteam.paths import main_chain_owner
    from aiteam.services.notices.detectors import installed_copies

    owner = main_chain_owner().get("installed_by")
    if owner == "package":
        raise ConfigChangeError("The desktop app owns this Claude Code profile. Manage its connection there.")
    if owner != "source":
        raise ConfigChangeError(
            "No source install is recorded for this config folder's hook chain (its owner record, or "
            "install_path.txt for a chain installed before owner records): plugin installs re-sync "
            "their hook copies on session start, nothing to do here."
        )
    diff = installed_copies.compare_sync()
    if diff is None:
        raise ConfigChangeError("The source tree to compare against was not found.")
    targets = [_chain_target(diff)] if diff.chain is not None else []
    edited = []
    for item in diff.stale:
        # The installers copy with the source's mtime, so a copy newer than its
        # source was changed on this machine after it was installed.
        local = not item.missing and _newer(item.installed, item.source)
        if local:
            edited.append(item.relative)
        verb = "create" if item.missing else "replace locally modified" if local else "replace"
        targets.append(Target(
            path=str(item.installed),
            action="create" if item.missing else "write",
            before_sha256="" if item.missing else sha256_file(item.installed),
            after_sha256=sha256_file(item.source),
            summary=f"{verb} {item.relative} from {item.source}",
            source=str(item.source),
            root=str(diff.config_dir),
            path_identity=path_identity(diff.config_dir, item.installed),
        ))
    baseline = diff.baseline
    skipped = tuple({"path": str(item.installed), "link": str(item.link or ""), "reason": item.reason}
                    for item in diff.skipped)
    warnings = []
    if skipped:
        warnings.append(
            f"{len(skipped)} copies are the user's (a link, or their own file) and are left alone (see skipped): "
            f"{', '.join(item.relative for item in diff.skipped[:5])}{', ...' if len(skipped) > 5 else ''}."
        )
    if edited:
        warnings.append(
            f"{len(edited)} of these copies were modified on this machine after the source file "
            f"({', '.join(edited[:5])}{', ...' if len(edited) > 5 else ''}); applying replaces the "
            "user's edits (a backup is kept next to each file). Tell the user before applying."
        )
    if baseline.branch and baseline.branch != "master":
        warnings.append(
            f"The baseline tree is on branch {baseline.branch}, not master: these copies would "
            "come from that branch. Confirm with the user before applying."
        )
    effects = []
    if diff.chain is not None:
        effects.append("hooks run the new version from their next run")
    if diff.stale:
        effects.append("skills, agents and commands need a Claude Code restart")
    restart = "; ".join(effects)
    copies = f"replace {len(diff.stale)} installed copies with the files from {baseline.root}" if diff.stale else ""
    switch = (f"switch the hook chain {diff.chain.current} -> {diff.chain.expected} (a new version folder, "
              "written and checked first; the previous version is kept)" if diff.chain is not None else "")
    what = "; ".join(part for part in (switch, copies) if part)
    deleted = ("Older hook version folders are removed (the running one, the previous one and any written in the "
               "last day stay); no other file is deleted." if diff.chain is not None else "No file is deleted.")
    return Plan(
        change="sync_installed_copies",
        targets=tuple(targets),
        baseline={"root": str(baseline.root), "branch": baseline.branch, "version": baseline.version},
        notice_key=diff.key if targets else "",
        summary=((what[:1].upper() + what[1:] + ". " + deleted) if what else "Nothing is behind.")
                + (f" {restart[0].upper()}{restart[1:]}." if restart else ""),
        warnings=tuple(warnings),
        skipped=skipped,
    )


def _newer(installed: Path, source: Path) -> bool:
    try:
        return installed.stat().st_mtime > source.stat().st_mtime + 1
    except OSError:
        return False


def _chain_target(diff: Any) -> Target:
    """The hook chain as one target: its CURRENT moves to the baseline's version (design §3.6, E11 row)."""
    from aiteam.hooks import hook_versions

    chain = diff.chain
    current = chain.chain / hook_versions.CURRENT
    seen = managed_paths.inspect(diff.config_dir, current)
    return Target(
        path=str(current),
        action="write" if seen.kind == "file" else "create",
        before_sha256=hashlib.sha256(seen.data).hexdigest() if seen.kind == "file" else "",
        after_sha256=hashlib.sha256(f"{chain.expected}\n".encode()).hexdigest(),
        summary=(f"switch the hook chain {chain.current} -> {chain.expected}: versions/{chain.expected}/ is "
                 "written whole and checked, then CURRENT names it; the registration is unchanged"),
        source=str(chain.source),
        root=str(diff.config_dir),
        path_identity=path_identity(diff.config_dir, current),
        backup=False,
    )


def _switch_chain(target: Target) -> None:
    """Install the baseline's hook chain and switch CURRENT to it (hook_versions plan and apply), then prune.

    The registration in settings.json is not rebuilt here; the prune keeps every entry
    stub as any update does (design §3.5), so every registered command still finds its script.
    """
    from aiteam.hooks import hook_versions
    from aiteam.services.notices.detectors import installed_copies

    root, current = Path(target.root), Path(target.path)
    baseline = installed_copies.baseline_at(Path(target.source).parent.parent)  # <root>/plugin/hooks
    found = installed_copies.baseline_release(baseline)
    if found is None:
        raise OSError(f"the hook files of {baseline.root} cannot be read")
    release, flat, retired = found
    chain = current.parent
    planned = hook_versions.plan(root, chain, release, installed_by="source", known=flat, retired=retired)
    try:
        hook_versions.apply(planned, owner={"installed_by": "source", "baseline": str(baseline.root),
                                            "version": release.version})
    except RuntimeError as exc:
        raise OSError(str(exc)) from exc
    hook_versions.prune(root, chain)


def _write_copy(target: Target) -> None:
    from aiteam.hooks import hook_versions

    if Path(target.path).name == hook_versions.CURRENT and not target.backup:
        _switch_chain(target)
    else:
        managed_paths.copy_file(Path(target.root), Path(target.source), Path(target.path))


CHANGES: dict[str, ChangeSpec] = {
    "sync_installed_copies": ChangeSpec(
        name="sync_installed_copies",
        description="Bring hook, skill, agent and command copies of a source install back in line "
                    "with the source tree (E11).",
        plan=_plan_sync_installed_copies,
        write=_write_copy,
    ),
}

# Changes with an agreed name whose implementation lands in a later batch.
# update_codex_adapter: the Codex batch registers it with ``apply_plan`` over
# scripts/codex_adapter.py (preview_update for the plan, apply_update with the
# original preview as expected_preview), keeping the adapter's preview dict in
# ``Plan.payload``.
RESERVED: dict[str, str] = {
    "update_codex_adapter": "the Codex batch (it runs codex_adapter.py update with --dry-run for the preview)",
}


def register_change(spec: ChangeSpec) -> None:
    """Add a change (the Codex batch registers update_codex_adapter here)."""
    CHANGES[spec.name] = spec
    RESERVED.pop(spec.name, None)


def _spec(change: str) -> ChangeSpec:
    if change in CHANGES:
        return CHANGES[change]
    if change in RESERVED:
        raise ConfigChangeError(f"{change} is not available yet; it arrives with {RESERVED[change]}.")
    known = ", ".join(sorted(CHANGES))
    raise ConfigChangeError(f"Unknown change {change!r}; known changes: {known}.")


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------


def _sign(plan: Plan, issued: int) -> str:
    digest = hmac.new(_KEY, str(issued).encode() + b"|" + plan.canonical(), hashlib.sha256).hexdigest()
    return f"{issued}.{digest[:32]}"


def _verify(plan: Plan, token: str, now: float) -> None:
    issued_text, _, _signature = token.partition(".")
    try:
        issued = int(issued_text)
    except ValueError:
        raise ConfigChangeError("The confirm_token is malformed; run the preview again.") from None
    if not 0 <= now - issued <= TOKEN_TTL_S:
        raise ConfigChangeError("The confirm_token has expired (10 minutes); run the preview again.")
    if not hmac.compare_digest(_sign(plan, issued), token):
        raise ConfigChangeError(
            "The files changed since the preview (or the token belongs to another preview or "
            "process); run the preview again and show it to the user."
        )


# ---------------------------------------------------------------------------
# Preview and apply
# ---------------------------------------------------------------------------


def preview(change: str, *, now: float | None = None) -> dict[str, Any]:
    """Blocking preview: the plan plus a ``confirm_token`` (empty when nothing to do)."""
    plan = _spec(change).plan()
    issued = int(now if now is not None else time.time())
    return {
        "change": plan.change,
        "mode": "preview",
        "summary": plan.summary,
        "baseline": plan.baseline,
        "warnings": list(plan.warnings),
        "notice_key": plan.notice_key,
        "targets": [asdict(target) for target in plan.targets],
        "skipped": list(plan.skipped),
        "confirm_token": _sign(plan, issued) if plan.targets else "",
        "expires_in_s": TOKEN_TTL_S if plan.targets else 0,
        "nothing_to_do": not plan.targets,
    }


def backup_suffix(now: float) -> str:
    return ".bak-aiteam-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def apply(change: str, confirm_token: str, user_quote: str, *, now: float | None = None) -> dict[str, Any]:
    """Blocking apply: verify the token against a fresh preview, back up, write.

    Returns the data of the ``decision.user_config_write`` event (without host,
    session or tool, which the caller adds).
    """
    quote = (user_quote or "").strip()
    if not quote:
        raise ConfigChangeError("user_quote is required: pass the user's own words that approved the preview.")
    if not confirm_token:
        raise ConfigChangeError("confirm_token is required: run the preview first.")
    moment = now if now is not None else time.time()
    spec = _spec(change)
    plan = spec.plan()
    if not plan.targets:
        raise ConfigChangeError("Nothing to change any more; the preview is out of date.")
    _verify(plan, confirm_token, moment)
    suffix = backup_suffix(moment)
    base = {"change": plan.change, "notice_key": plan.notice_key, "baseline": plan.baseline,
            "user_quote": quote[:MAX_QUOTE_CHARS]}
    if spec.apply_plan is not None:
        try:
            result = spec.apply_plan(plan)
        except ConfigChangeError:
            raise
        except Exception as exc:
            message = f"{change}: the executor failed: {type(exc).__name__}: {exc}"
            raise ConfigChangeError(message, partial={
                **base, "targets": [], "status": "failed", "error": message[:300],
            }) from exc
        if not isinstance(result, dict) or not isinstance(result.get("targets"), list):
            raise ConfigChangeError(f"{change}: the executor returned no targets list.")
        return {**result, **base}
    if spec.write is None:
        raise ConfigChangeError(f"{change} has neither write nor apply_plan.")
    written: list[dict[str, Any]] = []
    physical: dict[str, Path] = {}  # managed root -> the folder it resolved to when the batch began
    for target in plan.targets:
        path = Path(target.path)
        backup = ""
        try:
            if not target.root:
                raise OSError(f"{path} names no managed folder; nothing is written outside one")
            # The whole batch stays in the folder the root resolved to at its start, even if
            # a root link is pointed elsewhere meanwhile (the token covered that folder).
            root = physical.setdefault(target.root, Path(os.path.realpath(target.root)))
            path = root / Path(target.path).relative_to(target.root)
            managed_paths.check(root, path)  # the folder chain included, before any backup
            copy = managed_paths.backup(root, path, suffix) if target.backup else None
            backup = str(copy) if copy else ""
            spec.write(replace(target, root=str(root), path=str(path)))
            after = sha256_file(path)
            if after != target.after_sha256:
                raise OSError(f"{path} does not match the previewed content after writing")
        except OSError as exc:
            message = f"write failed at {path}: {exc}"
            raise ConfigChangeError(message, partial={
                **base, "targets": written, "backup_suffix": suffix,
                "status": "partial" if written else "failed", "error": message[:300],
                "failed_target": {"path": target.path, "action": target.action, "backup": backup},
            }) from exc
        written.append({
            "path": target.path, "action": target.action,
            "before_sha256": target.before_sha256, "after_sha256": after, "backup": backup,
        })
    return {**base, "targets": written, "backup_suffix": suffix}


def compact_for_local_record(data: dict[str, Any], limit: int = 900) -> dict[str, Any]:
    """Fit event data to a UTF-8 byte budget without changing the online event.

    The caller reserves the envelope and newline. Caller identity, change and
    the target digest/count stay intact; keep at least one character of the
    user's quote. Refuse an impossible budget instead of claiming a record.
    """
    def size(value: dict[str, Any]) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def prefix(value: str, budget: int) -> str:
        return value.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore")

    def suffix(value: str, budget: int) -> str:
        return value.encode("utf-8")[-budget:].decode("utf-8", errors="ignore") if budget > 0 else ""

    if size(data) <= limit:
        return data
    targets = data.get("targets") or []
    digest = hashlib.sha256(json.dumps(targets, sort_keys=True).encode("utf-8")).hexdigest()
    fields = ("change", "notice_key", "user_quote", "host", "session_id", "tool", "status",
              "error", "backup_suffix", "settings_changed", "registration_changed")
    slim = {key: data[key] for key in fields if key in data}
    slim.update(target_count=len(targets), targets_sha256=digest,
                baseline_root=prefix(str((data.get("baseline") or {}).get("root", "")), 160))
    failed = data.get("failed_target")
    if isinstance(failed, dict):
        slim["failed_path"] = suffix(str(failed.get("path", "")), 160)
    quote = str(data.get("user_quote", ""))
    slim["user_quote"] = prefix(quote, 120)
    for key in ("baseline_root", "failed_path", "error", "notice_key", "backup_suffix"):
        if key not in slim:
            continue
        slim[key] = prefix(str(slim[key]), 160)
        excess = size(slim) - limit
        if excess > 0:
            trim = suffix if key == "failed_path" else prefix
            slim[key] = trim(slim[key], len(slim[key].encode("utf-8")) - excess)
            if not slim[key]:
                slim.pop(key)
    excess = size(slim) - limit
    if excess > 0:
        shortened = prefix(slim["user_quote"], len(slim["user_quote"].encode("utf-8")) - excess)
        slim["user_quote"] = shortened or quote[:1]
    if size(slim) > limit:
        raise ValueError("Local consent budget cannot hold caller identity, change, quote and target digest")
    return slim


# Keep token/quote verification and recording in the shared protocol; the
# Codex executor owns its complete transaction and every physical backup.
from aiteam.services import codex_config_change  # noqa: E402

register_change(ChangeSpec(
    name="update_codex_adapter",
    description="Update Codex files from the current installation receipt's source (E13).",
    plan=codex_config_change.plan,
    apply_plan=codex_config_change.apply_plan,
))
