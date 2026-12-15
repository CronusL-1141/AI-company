"""Notice ledger: register and clear notices, import hook records, answer an exit (design §5.6, §17).

Everything here runs inside API requests; nothing is scheduled. Which key an exit
gets is ``delivery.verdict``; this module reads the rows it needs, records the
hooks' receipts, checks the writes of unreliable exits, gives what the verdict
and the budget allow, and renders it. Receipts and the check settle one giving
each (``delivery.giving_id``): evidence of an earlier giving settles nothing.

A per-process memory holds conveniences that are safe to lose on restart, keyed
by session and context generation: notices a session start had to hold back
(offered again at the next prompt), a prompt counter (for the channel reminder),
the keys whose model note already went out while the budget held their user line
back (a restart only repeats that note once), and the last time a user prompt
was seen per project (the "user is present" hint).

The line budget limits what the user sees. It never silences the model: an
entry the model acts on (``tell_model_when_held``) still reaches it when its
user line is held back.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from aiteam.clock import parse_utc, utc_now
from aiteam.services.codex_home import resolve_installation
from aiteam.services.notices import delivery, install_scope, transcript
from aiteam.services.notices.catalog import (
    CATALOG,
    SEVERITY_RANK,
    CatalogEntry,
    render_entry,
)
from aiteam.services.notices.detectors import (
    DetectContext,
    DetectorRun,
    Scope,
    host_versions,
    run_detectors,
    selected,
    session_launch_intro,
)
from aiteam.services.notices.detectors.channels import (
    ChannelMentionDetector,
    MentionInbox,
    legacy_mention_reader,
    offered,
    prompt_mention_inbox,
)
from aiteam.services.notices.waiting import OPEN_STATUSES
from aiteam.types import (
    EventType,
    Notice,
    NoticeDelivery,
    NoticeSeverity,
    NoticeStatus,
    PendingRequest,
    PendingResponse,
)

logger = logging.getLogger(__name__)

LOST_AFTER = timedelta(minutes=10)
DEADLINE_S = {"SessionStart": 1.5, "UserPromptSubmit": 0.6}
PRESENCE_WINDOW = timedelta(minutes=15)
CHANNEL_REMINDER_EVERY = 3
MAX_LOCAL_RECORDS = 500
# Local lines that only exist while the API is unreachable: an import proves
# the API answers now, so they are history the moment they arrive.
_CLEARED_BY_CONTACT = frozenset({"api_down", "api_starting", "install_in_progress"})
# Notices a tool may dismiss through the local record file when the API was
# down: "skip" on an unregistered folder (dismiss_project_registration).
_DISMISSABLE_OFFLINE = frozenset({"unregistered_dir"})
# A successful install supersedes the failure and progress lines before it.
_CLEARS_ON_IMPORT = {
    "install_done": ("install_failed:", "install_in_progress:"),
    "install_upgraded": ("install_failed:", "install_in_progress:"),
}
# Fields a consent record may carry into its decision.user_config_write event
# (design §5.9 plus the partial-write and compact local forms); anything else is dropped.
CONSENT_FIELDS = frozenset({
    "at", "ts", "source", "change", "notice_key", "host", "session_id", "tool", "user_quote",
    "baseline", "targets", "backup", "backup_suffix", "status", "error", "failed_target", "failed_path",
    "target_count", "targets_sha256", "baseline_root", "settings", "settings_changed",
    "entries_removed", "folder_removed", "files_removed",
})
_UUID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "aiteam:user-notice")
_KEY_RE = re.compile(r"^[a-z_]+(:.*)?$", re.DOTALL)

CHANNEL_REMINDER = {
    "zh": "[信道未读] 仍有 {n} 条点名 {reader} 的消息未清零：用 channel_unread 查看，读完用 channel_read_ack 清零。",
    "en": "[channel unread] {n} mentions of {reader} are still not cleared: check channel_unread, "
          "then clear them with channel_read_ack.",
}


# (database, host, session, context generation): one context of one session.
_ContextKey = tuple[str, str, str, str]


@dataclass
class _Memory:
    carry: dict[_ContextKey, set[str]] = field(default_factory=dict)
    prompts: dict[_ContextKey, int] = field(default_factory=dict)
    told: dict[_ContextKey, set[str]] = field(default_factory=dict)
    last_prompt: dict[tuple[str, str], datetime] = field(default_factory=dict)


_memory = _Memory()


def reset_memory() -> None:
    """Forget per-process conveniences (tests)."""
    global _memory  # noqa: PLW0603
    _memory = _Memory()


def _db_key(repo) -> str:
    return getattr(repo, "_db_url", "") or ""


def note_prompt(repo, project_id: str, now: datetime) -> None:
    _memory.last_prompt[(_db_key(repo), project_id or "")] = now


def user_recently_active(repo, project_id: str, now: datetime | None = None) -> datetime | None:
    """Time of the last user prompt in this project within the presence window."""
    now = now or utc_now()
    seen = _memory.last_prompt.get((_db_key(repo), project_id or ""))
    if seen is not None and now - seen <= PRESENCE_WINDOW:
        return seen
    return None


def _event_label(event: str, source: str) -> str:
    return f"{event}:{source}" if event == "SessionStart" and source else event


def channel_reliable(event: str, source: str) -> bool:
    """Non-startup SessionStart stays unverified on both supported hosts."""
    return not (event == "SessionStart" and source != "startup")


def validate_notice(
    catalog_id: str, key: str, variant: str, params: Mapping[str, Any] | None, host: str = "",
) -> CatalogEntry:
    """Catalog check every ledger write goes through (detectors, hooks, the API).

    Raises ValueError for an unknown or synthetic entry, a key that does not
    start with the entry id, an unknown variant, an undeclared parameter, a
    host audience the entry is never pushed to, or a missing host on a
    ``per_host`` entry.
    """
    entry = CATALOG.get(catalog_id)
    if entry is None or not entry.ledger:
        raise ValueError(f"unknown catalog id: {catalog_id}")
    if not key.startswith(catalog_id) or not _KEY_RE.match(key) or len(key) > 512:
        raise ValueError("key must start with the catalog id")
    if variant and variant not in entry.variants:
        raise ValueError(f"unknown variant {variant!r} for {catalog_id}")
    if host and (host not in ("cc", "codex") or host not in entry.hosts):
        raise ValueError(f"host {host!r} is not an audience of {catalog_id}")
    if entry.per_host and not host:
        raise ValueError(f"{catalog_id} belongs to one host: give its host")
    unknown = set(params or {}) - set(entry.params)
    if unknown:
        raise ValueError(f"undeclared params for {catalog_id}: {sorted(unknown)}")
    return entry


def _in_scope(notice: Notice, scope: Scope) -> bool:
    if scope.project_id is not None and notice.project_id != scope.project_id:
        return False
    return notice.key in scope.keys or any(notice.key.startswith(prefix) for prefix in scope.prefixes)


async def apply_runs(
    repo, runs: Iterable[DetectorRun], now: datetime, *, source: str = "", host: str = "",
) -> None:
    """Upsert every finding; clear in-scope auto/superseded keys that were not found.

    ``host`` is the host of the request the detectors ran for: a finding of a
    ``per_host`` entry that names no host belongs to it (one that names a host,
    such as E15's older side, keeps that host).
    """
    for run in runs:
        if run.findings is None:
            continue  # failed or timed out: keep whatever is there
        found: set[str] = set()
        for finding in run.findings:
            if finding.catalog_id not in run.detector.catalog_ids:
                logger.warning("detector %s returned foreign id %s", run.detector.name, finding.catalog_id)
                continue
            entry = CATALOG.get(finding.catalog_id)
            audience = finding.host or (host if entry is not None and entry.per_host else "")
            try:
                validate_notice(finding.catalog_id, finding.key, finding.variant, finding.params, audience)
            except ValueError as exc:
                logger.warning("detector %s returned an invalid finding: %s", run.detector.name, exc)
                continue
            found.add(finding.key)
            await repo.upsert_notice(
                key=finding.key, catalog_id=finding.catalog_id, now=now,
                variant=finding.variant, params=dict(finding.params),
                project_id=finding.project_id, session_id=finding.session_id, host=audience,
                source=source or run.detector.name,
            )
        stale: list[str] = []
        candidates: list[Notice] = []
        for prefix in run.scope.prefixes:
            rows, _ = await repo.list_notices(
                statuses=OPEN_STATUSES, catalog_ids=run.detector.catalog_ids, key_prefix=prefix,
                project_ids=None if run.scope.project_id is None else [run.scope.project_id],
            )
            candidates.extend(rows)
        for key in run.scope.keys:
            row = await repo.get_notice(key)
            if row is not None and row.status.value in OPEN_STATUSES:
                candidates.append(row)
        for row in candidates:
            entry = CATALOG.get(row.catalog_id)
            if entry is None or row.key in found or not _in_scope(row, run.scope):
                continue
            if entry.clear in ("auto", "superseded"):
                stale.append(row.key)
        if stale:
            await repo.clear_notices(sorted(set(stale)), now)


async def expire_ttl(repo, now: datetime, *, retire_comparisons: bool = True) -> None:
    """Clear aged-out notices and retire open E15 package-version comparisons."""
    if retire_comparisons:
        host_notices, _ = await repo.list_notices(statuses=OPEN_STATUSES, catalog_ids=[host_versions.CATALOG_ID])
        retired = [row.key for row in host_notices if host_versions.is_legacy_key(row.key)]
        if retired:
            await repo.clear_notices(retired, now)
    for entry in CATALOG.values():
        ttl = entry.ttl_seconds
        if ttl is None:
            continue
        rows, _ = await repo.list_notices(statuses=OPEN_STATUSES, catalog_ids=[entry.id])
        expired = [row.key for row in rows if now - row.last_seen_at > timedelta(seconds=ttl)]
        if expired:
            await repo.clear_notices(expired, now)


def _record_time(record: Mapping[str, Any], now: datetime) -> datetime:
    stamp = parse_utc(str(record.get("at") or "")) if record.get("at") else None
    return stamp if stamp is not None and stamp <= now + timedelta(minutes=5) else now


def _clean_params(entry: CatalogEntry, params: object) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    return {name: params[name] for name in entry.params if name in params and len(str(params[name])) <= 4096}


async def import_local_records(
    repo, host: str, records: Iterable[Mapping[str, Any]], now: datetime,
) -> dict[str, str]:
    """Import a hook's local notice file entries; returns the receipts: delivery id -> exit event.

    Idempotent by record uuid: a local line becomes a notice row (upsert by
    key) plus one delivery row with a uuid5-derived id (``INSERT OR IGNORE``);
    a consent record becomes one ``decision.user_config_write`` event with a
    uuid5-derived id. A ``notice_dismiss`` record (the user declined while the
    API was unreachable) dismisses its notice if it exists; only the entries in
    ``_DISMISSABLE_OFFLINE`` may be dismissed this way.
    """
    receipts: dict[str, str] = {}
    for record in list(records)[:MAX_LOCAL_RECORDS]:
        if not isinstance(record, Mapping):
            continue
        record_id = str(record.get("uuid") or "")
        kind = record.get("kind")
        if kind == "emitted":
            ids = record.get("delivery_ids")
            if isinstance(ids, list):
                exit_event = str(record.get("event") or "")[:64]
                for item in ids:
                    if isinstance(item, str) and len(item) <= 64:
                        _add_receipt(receipts, item, exit_event)
            continue
        if not record_id or len(record_id) > 64:
            continue
        if kind == "consent":
            data = {name: value for name, value in record.items() if name in CONSENT_FIELDS}
            data.setdefault("host", host)
            await repo.create_event_once(
                str(uuid.uuid5(_UUID_NAMESPACE, f"consent:{record_id}")),
                EventType.DECISION_USER_CONFIG_WRITE.value,
                f"notice:{host}",
                data,
            )
            continue
        if kind == "notice_dismiss":
            key = str(record.get("key") or "")
            if len(key) <= 512 and key.split(":", 1)[0] in _DISMISSABLE_OFFLINE and ":" in key:
                notice = await repo.get_notice(key)
                if notice is not None and notice.status != NoticeStatus.DISMISSED:
                    await repo.set_notice_status(key, NoticeStatus.DISMISSED, _record_time(record, now))
            continue
        if kind != "local_notice":
            continue
        entry = CATALOG.get(str(record.get("catalog_id") or ""))
        key = str(record.get("key") or "")
        if entry is None or not entry.local or not key.startswith(entry.id) or len(key) > 512:
            continue
        if not _KEY_RE.match(key):
            continue
        at = _record_time(record, now)
        session_id = str(record.get("session_id") or "")[:256]
        finished = entry.clear == "once" or entry.id in _CLEARED_BY_CONTACT
        await repo.upsert_notice(
            key=key, catalog_id=entry.id, now=at,
            variant=str(record.get("variant") or "")[:64] if str(record.get("variant") or "") in entry.variants else "",
            params=_clean_params(entry, record.get("params")),
            project_id=str(record.get("project_id") or "")[:64],
            session_id=session_id if entry.render_at & {"immediate"} else "",
            source=str(record.get("source") or "hook")[:100],
            status=NoticeStatus.CLEARED if finished else NoticeStatus.ACTIVE,
        )
        if record.get("displayed") is False:
            continue  # over the per-session cap for immediate lines: registered, not shown
        language = record.get("language") if record.get("language") in ("zh", "en") else "en"
        # Same channel rule as ledger lines: a local line written at a resume,
        # clear or compact start may not have been displayed, so it is not
        # recorded as confirmed (the hook's own prompt fallback covers E01).
        hook_event = str(record.get("event") or "hook")
        base_event, _, start_source = hook_event.partition(":")
        reliable = channel_reliable(base_event, start_source or "startup")
        await repo.insert_notice_delivery_if_absent(NoticeDelivery(
            id=str(uuid.uuid5(_UUID_NAMESPACE, f"local:{record_id}")),
            key=key, host=host, session_id=session_id,
            event=("local:" + hook_event)[:64],
            channel_reliable=reliable, language=language,
            claimed_at=at, emitted_at=at, confirmed_at=at if reliable else None,
        ))
        for prefix in _CLEARS_ON_IMPORT.get(entry.id, ()):
            rows, _ = await repo.list_notices(statuses=OPEN_STATUSES, key_prefix=prefix)
            if rows:
                await repo.clear_notices([row.key for row in rows], at)
    return receipts


def _add_receipt(receipts: dict[str, str], delivery_id: str, exit_event: str) -> None:
    """One more receipt for a delivery id; a prompt exit (reliable) wins over any other."""
    if receipts.get(delivery_id) != "UserPromptSubmit":
        receipts[delivery_id] = exit_event or receipts.get(delivery_id, "")


def _by_giving(receipts: Mapping[str, str]) -> dict[tuple[str, datetime], str]:
    """Receipts keyed by the giving they are for; a bare row id (a giving of an older API) settles nothing."""
    givings: dict[tuple[str, datetime], str] = {}
    for delivery_id, exit_event in receipts.items():
        giving = delivery.parse_giving(delivery_id)
        if giving is not None:
            givings[giving] = exit_event
    return givings


@dataclass
class _Pick:
    notice: Notice
    entry: CatalogEntry
    unit: delivery.Unit
    own: NoticeDelivery | None  # this session's undelivered row in the unit: given again, free of budget


def _context_key(repo, req: PendingRequest) -> _ContextKey:
    return (_db_key(repo), req.host, req.session_id or "", req.context_gen or "")


def _for_installation(notice: Notice, ctx: DetectContext) -> bool:
    from aiteam.services.notices.detectors.registration import scope_folder

    entry = CATALOG.get(notice.catalog_id)
    if entry is None or not entry.installation_scope:
        return True
    folder = scope_folder(notice.project_id)
    prefix = (install_scope.project_prefix(notice.catalog_id, ctx.host, folder) if folder
              else install_scope.key_prefix(notice.catalog_id, ctx.host, ctx.codex))
    return bool(prefix and notice.key.startswith(prefix))


async def _rows_by_key(repo, host: str, session_id: str, shared_keys: list[str]) -> dict[str, list[NoticeDelivery]]:
    """This session's rows, plus every session's rows of the keys whose unit spans sessions."""
    rows = {row.id: row for row in await repo.list_notice_deliveries(host=host, session_id=session_id)}
    if shared_keys:
        rows.update({row.id: row for row in await repo.list_notice_deliveries(host=host, keys=shared_keys)})
    grouped: dict[str, list[NoticeDelivery]] = {}
    for row in rows.values():
        grouped.setdefault(row.key, []).append(row)
    return grouped


def _written_here(
    ask: delivery.Ask, rows: Mapping[str, list[NoticeDelivery]], notices: Mapping[str, Notice], now: datetime,
) -> list[tuple[NoticeDelivery, Notice, CatalogEntry]]:
    """This session's rows written but not delivered, in their units, for notices still meant for it."""
    waiting: list[tuple[NoticeDelivery, Notice, CatalogEntry]] = []
    for key, key_rows in rows.items():
        notice = notices.get(key)
        entry = CATALOG.get(notice.catalog_id) if notice is not None else None
        if notice is None or entry is None or not delivery.audience(entry, notice, ask, now):
            continue
        unit = delivery.unit_of(entry, key, ask, now)
        waiting.extend(
            (row, notice, entry) for row in key_rows
            if unit.holds(row) and row.session_id == ask.session_id and row.emitted_at is not None
            and row.confirmed_at is None and not row.event.startswith(delivery.LOCAL_EVENT_PREFIX)
        )
    return waiting


async def _check_written(
    repo, req: PendingRequest, ask: delivery.Ask, rows: dict[str, list[NoticeDelivery]],
    notices: Mapping[str, Notice], now: datetime,
) -> set[str]:
    """At a prompt: settle this session's written, undelivered rows; returns the unseen ones (§17.5 check table).

    Each row is checked against its own latest giving: the transcript message must
    come from the exit it was given at and not before it (``transcript.shows``,
    design §17.1). Shown: delivered. Readable
    but not there: unseen, so the verdict gives it again on this prompt. Not
    readable (Codex, a bad path, a /clear line off the fullscreen renderer): unseen
    at action level and above; below it the row stays as it is, written in this
    session and delivered for nobody. Delivered rows are updated in ``rows`` too.
    """
    waiting = _written_here(ask, rows, notices, now)
    if not waiting:
        return set()
    since = min(row.claimed_at for row, _, _ in waiting)
    # Codex rollout model-context text is not proof of a visible hook line: unknown.
    messages = (
        await transcript.displayed_messages(req.transcript_path, since=since)
        if req.host == "cc" else None
    )
    # A /clear line is in the transcript whether or not it was painted; only the
    # fullscreen renderer paints it, so elsewhere its record proves nothing.
    clear_visible = (
        await transcript.clear_lines_visible(req.cwd, req.facts.tui_env)
        if messages is not None and any(row.event == "SessionStart:clear" for row, _, _ in waiting) else False
    )
    shown_rows: set[tuple[str, datetime]] = set()
    unseen: set[str] = set()
    for row, notice, entry in waiting:
        shown = messages if row.event != "SessionStart:clear" or clear_visible else None
        if shown is None:
            if SEVERITY_RANK[entry.severity] >= SEVERITY_RANK[NoticeSeverity.ACTION]:
                unseen.add(row.id)  # unknown whether shown: only action-level items are worth a repeat
            continue
        plain = render_entry(
            entry, variant=notice.variant, language=row.language, host=req.host, params=notice.params,
        ).plain
        if transcript.shows(shown, plain, given_event=row.event, given_at=row.claimed_at):
            shown_rows.add((row.id, row.claimed_at))
        else:
            unseen.add(row.id)
    if shown_rows:
        await repo.confirm_notice_deliveries(shown_rows, now)
        settled = {row_id for row_id, _ in shown_rows}
        for key, key_rows in rows.items():
            rows[key] = [row.model_copy(update={"confirmed_at": now}) if row.id in settled else row
                         for row in key_rows]
    return unseen


async def _give(repo, req: PendingRequest, ask: delivery.Ask, pick: _Pick, now: datetime,
                language: str) -> str | None:
    """Give one picked key through the guarded statement; its giving id, or None when it did not land.

    A new row also needs this context's budget, counted inside the statement.
    """
    row = NoticeDelivery(
        key=pick.notice.key, host=req.host, session_id=req.session_id, context_gen=req.context_gen,
        event=_event_label(req.event, req.source), channel_reliable=channel_reliable(req.event, req.source),
        language=language, claimed_at=now,
    )
    unit, again = pick.unit, pick.own
    given = await repo.give_notice_delivery(
        row, refresh=again.id if again is not None else None,
        unit_session=unit.session_id, unit_context=unit.context_gen,
        delivered_after=unit.delivered_after, inflight_after=now - delivery.INFLIGHT,
        budget=delivery.budget_limits(ask) if again is None else None,
    )
    return delivery.giving_id((again or row).id, now) if given else None


async def pending(repo, req: PendingRequest, *, now: datetime | None = None, registry=None) -> PendingResponse:
    """POST /api/notices/pending: import, detect, check, judge, give, render."""
    from aiteam.api.language import resolve_language
    from aiteam.services.notices.detectors.registration import dir_scope, resolve_project_id
    from aiteam.services.notices.detectors.registration import sweep as registration_sweep

    now = now or utc_now()
    facts = req.facts
    session_id = req.session_id or ""
    event = req.event
    timing = delivery.TIMING.get(event)

    project_id, real = await resolve_project_id(repo, req.cwd) if req.cwd else ("", "")
    if req.project_id:
        project_id = req.project_id
    language = (await resolve_language(
        cwd=req.cwd or None, host=req.host, fallback_language=facts.fallback_language or None,
    ))["effective"]

    receipts = {delivery_id: "" for delivery_id in facts.emitted[:MAX_LOCAL_RECORDS]}
    for delivery_id, exit_event in (await import_local_records(repo, req.host, facts.local_records, now)).items():
        _add_receipt(receipts, delivery_id, exit_event)
    await repo.mark_notice_deliveries_emitted(_by_giving(receipts), now)
    await repo.mark_notice_deliveries_lost(claimed_before=now - LOST_AFTER, now=now)
    codex = await install_scope.reported_installation(req)
    await expire_ttl(repo, now, retire_comparisons=req.host != "codex" or codex is not None)
    await registration_sweep(repo, now)

    memory_key = _context_key(repo, req)
    if event == "UserPromptSubmit":
        note_prompt(repo, project_id, now)
        _memory.prompts[memory_key] = _memory.prompts.get(memory_key, 0) + 1

    mention_inbox = None
    checked: dict[str, set[str]] = {}
    if timing == "prompt":
        mention_inbox = await prompt_mention_inbox(
            repo, host=req.host, session_id=session_id, project_id=project_id, hook_reader=req.reader,
        )
    ctx = DetectContext(
        host=req.host, event=event, source=req.source, session_id=session_id, cwd=req.cwd,
        project_id=project_id, facts={"real_dir": real}, now=now, repo=repo, mention_inbox=mention_inbox,
        codex=codex,
    )
    if timing is not None:
        runs = await run_detectors(
            ctx, selected(ctx, timing, fresh=False, registry=registry), budget_s=DEADLINE_S.get(event),
        )
        await apply_runs(repo, runs, now, host=req.host)
        checked = _verified_installations(runs)
        if mention_inbox is not None and mention_inbox.session_id and any(
            isinstance(run.detector, ChannelMentionDetector) and run.findings is None for run in runs
        ):
            # A stale session row may refer to mail that another session has since taken over.
            mention_inbox = None

    response = PendingResponse(language=language, project_id=project_id)
    if timing is None or not session_id:
        return response

    scopes = {"", project_id}
    if real:
        scopes.add(dir_scope(real))
    ask = delivery.Ask(req.host, session_id, req.context_gen or "", event, req.source, frozenset(scopes))
    active, _ = await repo.list_notices(statuses=OPEN_STATUSES)
    # An introduction carried over from startup can outlive the setting that enabled it.
    active = [
        row for row in active
        if offered(row, mention_inbox, project_id)
        and _for_installation(row, ctx)
        and (row.catalog_id not in checked or row.key in checked[row.catalog_id])
        and (row.catalog_id != session_launch_intro.CATALOG_ID or session_launch_intro.available())
    ]
    picks, own_rows = await _judge(repo, req, ask, active, _memory.carry.get(memory_key, set()), now)
    if timing == "prompt":
        picks = await _recheck_deferred_installations(ctx, picks, registry)
    chosen = await _give_within_budget(repo, req, ask, picks, own_rows, now, language)

    chosen_keys = {pick.notice.key for pick, _ in chosen}
    held = [pick for pick in picks if pick.notice.key not in chosen_keys]
    _carry_over(memory_key, event, chosen_keys, held)

    user_lines, model_notes = _rendered(req, language, chosen, len(held))
    response.delivery_ids = [delivery_id for _, delivery_id in chosen]
    told, held_now = _told_while_held(req, language, held, memory_key)
    model_notes += list(held_now.values())
    if event == "UserPromptSubmit" and mention_inbox is not None:
        reminder = _channel_reminder(
            mention_inbox, project_id, active, own_rows, chosen_keys | set(held_now), told, language, memory_key,
        )
        if reminder:
            model_notes.append(reminder)
    if event == "UserPromptSubmit":
        # Outside the catalog and the line budget: the session's channel names and outcomes.
        from aiteam.services.notices.identity_note import identity_note

        note = await identity_note(repo, session_id=session_id, context_gen=req.context_gen or "",
                                   entrypoint=req.facts.entrypoint, language=language)
        if note:
            model_notes.append(note)

    response.user_text = "\n".join(user_lines)
    response.model_text = "\n\n".join(model_notes)
    return response


def _verified_installations(runs: Iterable[DetectorRun]) -> dict[str, set[str]]:
    """An unknown installation keeps its history but cannot trigger a repair instruction."""
    checked: dict[str, set[str]] = {}
    for run in runs:
        for item in run.detector.catalog_ids:
            if (entry := CATALOG.get(item)) and entry.installation_scope:
                checked[item] = {f.key for f in run.findings or () if f.catalog_id == item}
    return checked


async def _recheck_deferred_installations(ctx: DetectContext, picks: list[_Pick], registry) -> list[_Pick]:
    """Recheck a held repair instruction only when it is due again, after any user repair."""
    due = {pick.notice.catalog_id for pick in picks if pick.entry.installation_scope}
    if not due:
        return picks
    detectors = [detector for detector in selected(ctx, "session_start", fresh=False, registry=registry)
                 if due.intersection(detector.catalog_ids)]
    runs = await run_detectors(ctx, detectors, budget_s=DEADLINE_S["UserPromptSubmit"])
    await apply_runs(ctx.repo, runs, ctx.now, host=ctx.host)
    checked = _verified_installations(runs)
    return [pick for pick in picks
            if pick.notice.catalog_id not in checked or pick.notice.key in checked[pick.notice.catalog_id]]


async def _judge(
    repo, req: PendingRequest, ask: delivery.Ask, active: list[Notice], carried: set[str], now: datetime,
) -> tuple[list[_Pick], list[NoticeDelivery]]:
    """Every open notice through the verdict: the keys to give, ranked, and this session's rows."""
    notices = {row.key: row for row in active}
    shared = [row.key for row in active if (entry := CATALOG.get(row.catalog_id)) is not None
              and delivery.audience(entry, row, ask, now)
              and delivery.unit_of(entry, row.key, ask, now).session_id is None]
    rows = await _rows_by_key(repo, req.host, ask.session_id, shared)
    unseen = await _check_written(repo, req, ask, rows, notices, now) if req.event == "UserPromptSubmit" else set()
    picks: list[_Pick] = []
    for notice in active:
        entry = CATALOG.get(notice.catalog_id)
        if entry is None:
            continue
        key_rows = rows.get(notice.key, [])
        if delivery.verdict(entry, notice, ask, key_rows, carried=notice.key in carried, unseen=unseen,
                            now=now) is not delivery.Verdict.GIVE:
            continue
        unit = delivery.unit_of(entry, notice.key, ask, now)
        picks.append(_Pick(notice, entry, unit, delivery.own_row(unit, key_rows)))
    picks.sort(key=lambda pick: delivery.rank(pick.entry, pick.notice))
    own_rows = [row for key_rows in rows.values() for row in key_rows if row.session_id == ask.session_id]
    return picks, own_rows


async def _give_within_budget(
    repo, req: PendingRequest, ask: delivery.Ask, picks: list[_Pick], own_rows: list[NoticeDelivery],
    now: datetime, language: str,
) -> list[tuple[_Pick, str]]:
    """Give in rank order up to the output's line limit; new rows also need this context's budget.

    ``budget_left`` only spares the statements a spent budget would refuse anyway;
    the give statement counts again inside its write. Returns what was given,
    with its giving id.
    """
    budget = delivery.budget_left(own_rows, ask)
    chosen: list[tuple[_Pick, str]] = []
    for pick in picks:
        if len(chosen) >= delivery.PER_OUTPUT[req.host]:
            break
        if pick.own is None and budget <= 0:
            continue
        delivery_id = await _give(repo, req, ask, pick, now, language)
        if delivery_id is not None:
            chosen.append((pick, delivery_id))
            budget -= pick.own is None
    return chosen


def _carry_over(memory_key: _ContextKey, event: str, given: set[str], held: list[_Pick]) -> None:
    """What a session start judged due but did not give waits for the next fetch of this context.

    Changed in place, never written back from a copy: another exit of the same
    context may have changed the set while this one awaited the database.
    """
    carried = _memory.carry.setdefault(memory_key, set())
    carried -= given
    if event == "SessionStart":
        carried |= {pick.notice.key for pick in held}


def _rendered(req: PendingRequest, language: str, chosen: list[tuple[_Pick, str]],
              remaining: int) -> tuple[list[str], list[str]]:
    """User lines and model notes of the given keys, plus the summary line for what remains."""
    reliable = channel_reliable(req.event, req.source)
    entrypoint = req.facts.entrypoint
    user_lines: list[str] = []
    model_notes: list[str] = []
    for pick, _ in chosen:
        rendered = render_entry(
            pick.entry, variant=pick.notice.variant, language=language, host=req.host,
            params=pick.notice.params, entrypoint=entrypoint, reliable=reliable,
            pending_count=remaining if req.host == "codex" else 0,
        )
        user_lines.append(rendered.line)
        if rendered.model:
            model_notes.append(rendered.model)
    if user_lines and remaining and req.host != "codex":
        summary = render_entry(
            CATALOG["more_pending"], language=language, host=req.host, params={"n": remaining},
            entrypoint=entrypoint, reliable=reliable,
        )
        user_lines.append(summary.line)
        model_notes.append(summary.model)
    return user_lines, model_notes


def _told_while_held(
    req: PendingRequest, language: str, held: list[_Pick], memory_key: _ContextKey,
) -> tuple[set[str], dict[str, str]]:
    """Held back by the budget, but the model is the one to act: its note, once per context.

    Returns every key told in this context and the notes added now (key -> note).
    """
    told = _memory.told.get(memory_key, set())
    notes: dict[str, str] = {}
    for pick in held:
        key = pick.notice.key
        if not pick.entry.tell_model_when_held or key in told:
            continue
        notes[key] = render_entry(
            pick.entry, variant=pick.notice.variant, language=language, host=req.host,
            params=pick.notice.params, entrypoint=req.facts.entrypoint, held=True,
        ).model
    if notes:
        told = _memory.told[memory_key] = told | set(notes)
    return told, notes


def _channel_reminder(
    inbox: MentionInbox, project_id: str, active: list[Notice], deliveries: list[NoticeDelivery],
    sent_keys: set[str], told: set[str], language: str, memory_key: _ContextKey,
) -> str:
    """Every third prompt, one short model-only line for an inbox that stays unread.

    Only after the model got the full note for this inbox in this
    session (with its user line) or this context (held back by the budget);
    ``sent_keys`` went out in this very output and need no reminder.
    """
    if _memory.prompts.get(memory_key, 0) % CHANNEL_REMINDER_EVERY:
        return ""
    from aiteam.services.notices.render import clean_text

    prefix = inbox.prefix(project_id)
    notice = next((row for row in active if row.key.startswith(prefix)), None)
    if notice is None or notice.key in sent_keys:
        return ""
    if any(row.key.startswith(prefix) for row in deliveries) or any(key.startswith(prefix) for key in told):
        return CHANNEL_REMINDER[language].format(
            n=clean_text(notice.params.get("n", "?")), reader=clean_text(inbox.reader),
        )
    return ""


async def register(repo, *, key: str, catalog_id: str, variant: str = "", params: Mapping[str, Any] | None = None,
                   project_id: str = "", session_id: str = "", host: str = "", source: str = "",
                   now: datetime | None = None) -> Notice:
    """POST /api/notices: register or refresh one notice (catalog-validated)."""
    validate_notice(catalog_id, key, variant, params, host)
    return await repo.upsert_notice(
        key=key, catalog_id=catalog_id, now=now or utc_now(), variant=variant, params=dict(params or {}),
        project_id=project_id, session_id=session_id, host=host, source=source,
    )


_MENTIONS = ChannelMentionDetector()


async def recheck_mentions(
    repo, reader: str, project_id: str, *, inbox_names: Collection[str] | None = None,
    now: datetime | None = None,
) -> None:
    """Refresh open notices for inboxes affected by an ACK, including shared and task mail."""
    names = set(inbox_names if inbox_names is not None else (reader,)) - {""}
    if project_id and names:
        await _refresh_open_mentions(repo, project_id, now or utc_now(), acked_names=names)


async def release_mentions(repo, project_id: str, *, sessions: Iterable[str]) -> None:
    """Identity changes can remove mail from an existing session notice."""
    session_ids = set(sessions)
    if project_id and session_ids:
        await _refresh_open_mentions(repo, project_id, utc_now(), session_ids=session_ids)


async def _refresh_open_mentions(
    repo, project_id: str, now: datetime, *,
    session_ids: set[str] | None = None, acked_names: set[str] | None = None,
) -> None:
    """Recount affected open inboxes. New inboxes are detected on their next prompt."""
    from aiteam.storage.channel_identities import ChannelIdentityStore

    rows, _ = await repo.list_notices(
        statuses=OPEN_STATUSES, catalog_ids=_MENTIONS.catalog_ids, project_ids=[project_id],
    )
    if session_ids is not None:
        rows = [row for row in rows if row.session_id in session_ids]
    identities = {
        identity.session_id: identity for identity in await ChannelIdentityStore(repo.db_url).get_many(
            (row.session_id for row in rows if row.session_id), project_id=project_id,
        )
    }
    targets: dict[tuple[str, MentionInbox], None] = {}
    for row in rows:
        if row.host not in _MENTIONS.hosts:
            continue
        if row.session_id:
            identity = identities.get(row.session_id)
            if identity is None or (acked_names is not None and acked_names.isdisjoint(identity.inbox_names)):
                continue
            inbox = MentionInbox(identity.name, identity.session_id)
        else:
            reader = legacy_mention_reader(row.host)
            if acked_names is None or reader not in acked_names:
                continue
            inbox = MentionInbox(reader)
        if offered(row, inbox, project_id):
            targets[row.host, inbox] = None
    for host, inbox in targets:
        ctx = DetectContext(
            host=host, event="", source="", session_id=inbox.session_id, cwd="", project_id=project_id,
            facts={}, now=now, repo=repo, mention_inbox=inbox,
        )
        await apply_runs(repo, await run_detectors(ctx, [_MENTIONS]), now, host=host)


async def refresh(repo, *, host: str = "cc", now: datetime | None = None, registry=None) -> None:
    """``fresh=1``: run every detector that can run without a session."""
    now = now or utc_now()
    # An explicit inspection is about the service's own installation, without a calling hook.
    ctx = DetectContext(
        host=host, event="", source="", session_id="", cwd="", project_id="",
        facts={}, now=now, repo=repo,
        codex=await asyncio.to_thread(resolve_installation) if host == "codex" else None,
    )
    runs = await run_detectors(ctx, selected(ctx, None, fresh=True, registry=registry), budget_s=3.0)
    await apply_runs(repo, runs, now, host=host)
    await expire_ttl(repo, now)
