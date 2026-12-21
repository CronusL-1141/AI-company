"""One native session-log line as the facts the usage journal keeps, under a strict field whitelist.

``decode_line`` takes a complete line and the parse context of its file and returns
the next context with what the line states: at most one observation, and the quota
windows of the responses it accounts for.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aiteam.clock import from_timestamp
from aiteam.services.codex_initial_settings import initial_settings_match, row_time
from aiteam.services.codex_local_usage import parse_usage_time, unique_object
from aiteam.types import (
    CodexUsageContext,
    CodexUsagePendingResponse,
    CodexUsageTokens,
    CodexUsageWindow,
    CodexUsageWindowEvidence,
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,255}\Z")
_ROW_KINDS = ("session_meta", "turn_context", "event_msg", "token_usage_record")

# A token count states the usage of the response before it. A compaction writes its
# count at once but about the compacted history, so closeness stands in for equality.
_UNMATCHED_COUNT_WITHIN = timedelta(seconds=60)
_MAX_PENDING_RESPONSES = 16
# A log that names no bucket predates separately metered ones: there was only this one.
_MAIN_LIMIT = "codex"


@dataclass
class DecodedLine:
    """What one line states: an observation's own fields, and quota windows by response."""

    observation: dict | None = None
    windows: list[CodexUsageWindowEvidence] = field(default_factory=list)


def _diagnostic(code: str) -> DecodedLine:
    return DecodedLine({"kind": "diagnostic", "diagnostics": [code]})


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _tokens(value: object, diagnostics: list[str]) -> CodexUsageTokens | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        diagnostics.append("invalid_tokens")
        return None
    selected = {}
    for name in CodexUsageTokens.model_fields:
        if name in value:
            number = value[name]
            if type(number) is int and number >= 0:
                selected[name] = number
            else:
                diagnostics.append("invalid_tokens")
    return CodexUsageTokens(**selected)


def decode_line(raw: bytes, context: CodexUsageContext) -> tuple[CodexUsageContext, DecodedLine]:
    """The context after a complete line, and what the line states."""
    pending_turn_at = context.initial_settings_turn_at
    if pending_turn_at is not None:
        context = context.model_copy(update={"initial_settings_turn_at": None})
    try:
        row = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return CodexUsageContext(), _diagnostic("invalid_json")
    if not isinstance(row, dict):
        return CodexUsageContext(), _diagnostic("invalid_schema")
    kind, payload = row.get("type"), row.get("payload")
    if kind not in _ROW_KINDS:
        return context, DecodedLine()
    if not isinstance(payload, dict):
        return CodexUsageContext(), _diagnostic("invalid_schema")
    if kind == "session_meta":
        return _session_context(row, payload, context), DecodedLine()
    if kind == "turn_context":
        return _turn_context(row, payload, context), DecodedLine()
    if kind == "event_msg" and payload.get("type") == "thread_settings_applied":
        return _settings_context(row, payload, context, pending_turn_at), DecodedLine()
    if kind == "token_usage_record":
        return _response_record(row, payload, context)
    if payload.get("type") == "token_count":
        return _token_count(row, payload, context)
    return context, DecodedLine()


# ---------------------------------------------------------------- context lines


def _session_context(row: dict, payload: dict, context: CodexUsageContext) -> CodexUsageContext:
    """The context a session starts with. The log is the thread's it opens with: a fork repeats its parent's too."""
    session_id = _identifier(payload.get("id")) or _identifier(payload.get("session_id"))
    if context.session_id is not None and session_id != context.session_id:
        return context
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = (_identifier(payload.get("parent_thread_id")) or _identifier(payload.get("forked_from_id"))
              or (_identifier(spawn.get("parent_thread_id")) if isinstance(spawn, dict) else None))
    started_at = row_time(row)
    return CodexUsageContext(
        session_id=session_id,
        parent_thread_id=parent,
        provider=_identifier(payload.get("model_provider")),
        turn_context_seen=False,
        usage_seen=False,
        thread_service_tier=_identifier(payload.get("service_tier")),
        thread_service_tier_source="session_meta" if "service_tier" in payload else None,
        provider_evidence_at=started_at,
        session_child=bool(parent) or subagent is not None,
        session_source=_identifier(source),
        session_started_at=started_at,
        first_turn_seen=False,
        thread_service_tier_present="service_tier" in payload,
        ledger_seen=context.ledger_seen,
    )


def _turn_context(row: dict, payload: dict, context: CodexUsageContext) -> CodexUsageContext:
    turn_id = _identifier(payload.get("turn_id"))
    explicit_tier = "service_tier" in payload
    initial_turn_at = None
    if (context.session_id and context.turn_context_seen is False and context.usage_seen is False
            and not explicit_tier and context.thread_service_tier_source is None
            and turn_id and _identifier(payload.get("model"))):
        initial_turn_at = row_time(row)
    # Only a cursor that saw the session start can name its first turn.
    first_turn = {"first_turn_seen": True, "first_turn_id": turn_id} if context.first_turn_seen is False else {}
    return context.model_copy(update={
        "initial_settings_turn_at": initial_turn_at,
        "turn_context_seen": True,
        "turn_id": turn_id, "model": _identifier(payload.get("model")),
        "service_tier": (
            _identifier(payload["service_tier"]) if explicit_tier else context.thread_service_tier
        ),
        "service_tier_source": (
            "matching_turn_context" if explicit_tier else context.thread_service_tier_source
        ),
        "service_tier_present": True if explicit_tier else context.thread_service_tier_present,
        "service_tier_turn_id": turn_id,
        **first_turn,
    })


def _settings_context(
    row: dict, payload: dict, context: CodexUsageContext, pending_turn_at: datetime | None,
) -> CodexUsageContext:
    settings = payload.get("thread_settings")
    if initial_settings_match(row, turn_at=pending_turn_at,
                              session_id=context.session_id, model=context.model):
        context = context.model_copy(update={
            "service_tier": _identifier(settings["service_tier"]),
            "service_tier_source": "thread_settings",
            "service_tier_present": True,
        })
    if isinstance(settings, dict) and "model_provider_id" in settings:
        context = context.model_copy(update={
            "provider": _identifier(settings["model_provider_id"]), "provider_evidence_at": row_time(row),
        })
    if isinstance(settings, dict) and "service_tier" in settings:
        context = context.model_copy(update={
            "thread_service_tier": _identifier(settings["service_tier"]),
            "thread_service_tier_source": "thread_settings",
            "thread_service_tier_present": True,
        })
    return context


# ---------------------------------------------------------------- usage lines


def _response_record(row: dict, payload: dict, context: CodexUsageContext) -> tuple[CodexUsageContext, DecodedLine]:
    """A response with its own ID and usage; its quota window follows in the next token count."""
    context = context.model_copy(update={"usage_seen": True, "ledger_seen": True})
    observation, diagnostics = _usage_fields("ledger", row, payload, context)
    observation["usage"] = _tokens(payload.get("usage"), diagnostics)
    if observation["response_id"] is None:
        diagnostics.append("missing_response_id")
    observation["diagnostics"] = sorted(set(diagnostics))
    return _await_window(observation, context), DecodedLine(observation)


def _token_count(row: dict, payload: dict, context: CodexUsageContext) -> tuple[CodexUsageContext, DecodedLine]:
    """A cumulative count, which also states the quota windows its session is served under.

    Once the file has stated response records, the count repeats their usage: only
    its windows are kept. A file that never stated one keeps its counts as usage.
    """
    context = context.model_copy(update={"usage_seen": True})
    info = payload.get("info")
    context, windows = _stated_windows(row, payload, context)
    if info is None or context.ledger_seen:
        return context, DecodedLine(windows=windows)
    observation, diagnostics = _usage_fields("legacy", row, payload, context)
    if isinstance(info, dict):
        observation["total_token_usage"] = _tokens(info.get("total_token_usage"), diagnostics)
        observation["last_token_usage"] = _tokens(info.get("last_token_usage"), diagnostics)
    else:
        diagnostics.append("invalid_schema")
    observation["diagnostics"] = sorted(set(diagnostics))
    return context, DecodedLine(observation, windows)


def _usage_fields(kind: str, row: dict, payload: dict, context: CodexUsageContext) -> tuple[dict, list[str]]:
    """What both usage lines carry: time, identity, model, provider and tier, each with its evidence."""
    diagnostics: list[str] = []
    try:
        occurred_at = parse_usage_time(row.get("timestamp"))
    except ValueError:
        occurred_at = None
        diagnostics.append("invalid_timestamp")
    turn_id = _identifier(payload.get("turn_id"))
    model = _identifier(payload.get("model"))
    model_source = "payload" if model is not None else None
    if model is None and turn_id is not None and turn_id == context.turn_id and context.model:
        model, model_source = context.model, "matching_turn_context"
    if "model_provider" in payload:
        # The record states its own provider: it is evidence at its own time.
        provider, provider_evidence_at = _identifier(payload.get("model_provider")), occurred_at
    else:
        provider, provider_evidence_at = context.provider, context.provider_evidence_at
    service_tier, service_tier_source, service_tier_present = _service_tier(payload, turn_id, context)
    if model is None:
        diagnostics.append("missing_model")
    if provider is None:
        diagnostics.append("missing_provider")
    if service_tier is None:
        diagnostics.append("missing_service_tier")
    return {
        "kind": kind,
        "occurred_at": occurred_at, "response_id": _identifier(payload.get("response_id")),
        "session_id": context.session_id, "thread_id": _identifier(payload.get("thread_id")),
        "parent_thread_id": context.parent_thread_id, "turn_id": turn_id,
        "model": model, "model_source": model_source, "provider": provider,
        "service_tier": service_tier, "service_tier_source": service_tier_source,
        "service_tier_present": service_tier_present, "provider_evidence_at": provider_evidence_at,
        "session_child": context.session_child, "session_source": context.session_source,
        "session_started_at": context.session_started_at, "first_turn_id": context.first_turn_id,
    }, diagnostics


def _service_tier(
    payload: dict, turn_id: str | None, context: CodexUsageContext,
) -> tuple[str | None, str | None, bool | None]:
    """The tier a usage line was served at, its source, and whether a tier field was present at all.

    A turn snapshot wins over later settings changes, including explicit null.
    Without a matching turn, another turn's tier is not attached to this request.
    """
    if "service_tier" in payload:
        return _identifier(payload["service_tier"]), "payload", True
    if turn_id is not None and turn_id == context.service_tier_turn_id:
        return context.service_tier, context.service_tier_source, context.service_tier_present
    if (
        context.turn_context_seen is False
        and context.turn_id is None and context.service_tier_turn_id is None
        and context.service_tier_source is None
    ):
        return context.thread_service_tier, context.thread_service_tier_source, context.thread_service_tier_present
    return None, None, None


# ---------------------------------------------------------------- quota windows


def _await_window(observation: dict, context: CodexUsageContext) -> CodexUsageContext:
    """Remember the session's own response until a token count names its quota window.

    A response copied from another thread (a fork's replayed history) is left to that
    thread's log: the next count here may already belong to another account.
    """
    owner, response_id = observation["thread_id"], observation["response_id"]
    copied = owner != observation["session_id"] if owner is not None else context.session_child is True
    if response_id is None or observation["occurred_at"] is None or copied:
        return context
    usage = observation["usage"]
    pending = CodexUsagePendingResponse(
        response_id=response_id, occurred_at=observation["occurred_at"],
        input_tokens=usage.input_tokens if usage is not None else None,
        output_tokens=usage.output_tokens if usage is not None else None,
    )
    return context.model_copy(update={
        "awaiting_window": [*context.awaiting_window, pending][-_MAX_PENDING_RESPONSES:],
    })


def _stated_windows(
    row: dict, payload: dict, context: CodexUsageContext,
) -> tuple[CodexUsageContext, list[CodexUsageWindowEvidence]]:
    """The quota windows this count states, for the responses waiting for one.

    A count closes the responses before it, also when it states no window that can be
    used: the next count is a later response's, which another account may have made.
    """
    waiting = context.awaiting_window
    if not waiting:
        return context, []
    context = context.model_copy(update={"awaiting_window": []})
    limits = payload.get("rate_limits")
    stated_at = row_time(row)
    if not isinstance(limits, dict) or stated_at is None:
        return context, []
    primary, secondary = _quota_window(limits.get("primary")), _quota_window(limits.get("secondary"))
    if primary is None and secondary is None:
        return context, []
    info = payload.get("info")
    last = info.get("last_token_usage") if isinstance(info, dict) else None
    limit_id = _identifier(limits.get("limit_id")) or _MAIN_LIMIT
    evidence = [
        CodexUsageWindowEvidence(response_id=response.response_id, occurred_at=response.occurred_at,
                                 limit_id=limit_id, primary=primary, secondary=secondary)
        for response in waiting if _accounts_for(last, stated_at, response)
    ]
    return context, evidence


def _quota_window(window: object) -> CodexUsageWindow | None:
    if not isinstance(window, dict):
        return None
    minutes, resets_at = window.get("window_minutes"), window.get("resets_at")
    if type(minutes) is not int or minutes <= 0 or type(resets_at) is not int:
        return None
    try:
        return CodexUsageWindow(duration_ms=minutes * 60_000, resets_at=from_timestamp(resets_at))
    except (ValueError, OverflowError, OSError):
        return None


def _accounts_for(last: object, stated_at: datetime, response: CodexUsagePendingResponse) -> bool:
    if isinstance(last, dict) and response.input_tokens is not None and (
        (last.get("input_tokens"), last.get("output_tokens")) == (response.input_tokens, response.output_tokens)
    ):
        return True
    return timedelta(0) <= stated_at - response.occurred_at <= _UNMATCHED_COUNT_WITHIN
