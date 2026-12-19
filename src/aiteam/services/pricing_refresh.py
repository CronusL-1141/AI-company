"""On-demand Codex and Claude price updates from a single LiteLLM download.

A read on either page can start a daily check. Price gaps, prices not checked
for a day (a failed check) or unusable files allow an earlier retry. All
attempts, including failures, share a six-hour minimum interval. There is no
timer. A deployment-supplied catalog disables automatic downloads. A check that
finds the same prices only moves their check dates: no new catalog comes into use.

A one-shot child downloads and decodes the table once. Each provider checks
and publishes its own prices. The parent records both outcomes. Lifespan
exit and HTTP shutdown cancel the task and reap its child.

Nothing an exception says reaches the log or the state file: httpx names the
environment's proxy URL, credentials included. The child replies fixed codes, and
of the table only model names made of model-name characters; the parent checks the
reply, describes each code in fixed words and logs only the kind of a child
failure, never its stderr.
Design: docs/pricing-auto-maintenance-design.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aiteam import one_shot_child
from aiteam.atomic_write import write_text_atomically
from aiteam.clock import parse_utc, utc_now
from aiteam.config.pricing import LITELLM_TABLE_URL
from aiteam.one_shot_child import OneShotChild, OneShotChildError
from aiteam.services import claude_litellm, claude_pricing, claude_tariff
from aiteam.services.pricing import (
    bundled_catalog,
    choose_catalog,
    content_key,
    local_catalog_path,
    resolve_model,
)
from aiteam.services.pricing_litellm import CatalogRejected, build_catalog, decode_table
from aiteam.types import (
    REFRESH_MODEL_NAME_PATTERN,
    CatalogRefreshError,
    CatalogSkipReason,
    PricingAutoUpdate,
    PricingCatalog,
    PricingCatalogChoice,
    PricingClaudeCatalog,
    PricingRefreshAttempt,
    PricingRefreshDiagnostics,
)

logger = logging.getLogger(__name__)

TABLE_URL = LITELLM_TABLE_URL
MIN_ATTEMPT_INTERVAL = timedelta(hours=6)
# Prices are checked once a day; prices not checked for that long are due (after a failure, at six hours).
CHECK_INTERVAL = timedelta(days=1)
_EarlyReason = Callable[[PricingAutoUpdate], str | None]
# The whole download, from connecting to the last byte (not the time between chunks).
DOWNLOAD_SECONDS = 60.0
CHILD_TIMEOUT_SECONDS = 120.0
# The whole table is about 5.5 MB (2026-12); far more is not that table.
MAX_TABLE_BYTES = 64 * 1024 * 1024
# A stop waits this long for the killed child to be reaped; part of the HTTP exit budget.
STOP_SECONDS = 0.2
# The models a refresh left out are named in its reply up to this many.
SKIPPED_REPORTED = 20
_STATE_FILE = "fetch-state.json"
_CLAUDE_STATE_FILE = "claude-fetch-state.json"
_CODEX_FIELDS = {"last_attempt", "last_success_at"}
_CLAUDE_FIELDS = {"claude_last_attempt", "claude_last_success_at"}
_WHAT = "price table refresh"
_MODEL_NAME = re.compile(REFRESH_MODEL_NAME_PATTERN)
_ModelName = Annotated[str, Field(pattern=REFRESH_MODEL_NAME_PATTERN)]
# How the parent describes a failure: fixed words per code, never what an exception said.
_DESCRIPTIONS: dict[CatalogRefreshError, str] = {
    "timeout": "the download timed out",
    "proxy": "the proxy could not be reached or refused the request",
    "connect": "could not connect to the table's host",
    "http_status": "the table's host answered with an error status",
    "http": "the download failed",
    "too_large": "the table exceeded the size limit",
    "structure": "the table was not in the expected format, or listed no usable chat model for this provider",
    "rate_jump": "a rate moved more than tenfold against the catalog in use",
    "rate_order": "a rate broke output >= input >= cached input",
    "write": "the catalog could not be written to the data directory",
    "child": "the refresh process did not finish",
    "other": "an unclassified failure",
}
_HEADERS = {
    "Accept": "application/json", "User-Agent": "AI-Team-OS-pricing",
    # Uncompressed: the size budget then bounds the bytes received, and nothing is decoded.
    "Accept-Encoding": "identity",
}

_state_lock = threading.Lock()


# ---------------------------------------------------------------- files (blocking)


def state_path() -> Path:
    return local_catalog_path().parent / _STATE_FILE


def _write(path: Path, text: str) -> None:
    """Replace ``path`` atomically and durably; the pricing folder is created, the data directory must exist."""
    path.parent.mkdir(exist_ok=True)
    write_text_atomically(path, text, fsync=True)


def write_catalog(catalog: PricingCatalog, path: Path) -> None:
    _write(path, json.dumps(catalog.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n")


def _read_state_file(path: Path) -> PricingAutoUpdate:
    try:
        record = json.loads(path.read_bytes())
        if isinstance(record, dict):
            record.pop("enabled", None)  # Pre-v7 preference, no longer honored.
        return PricingAutoUpdate.model_validate(record)
    except FileNotFoundError:
        return PricingAutoUpdate()
    except (OSError, ValueError) as exc:
        logger.warning("Price refresh state unreadable, using the defaults: %s", type(exc).__name__)
        return PricingAutoUpdate()


def read_state() -> PricingAutoUpdate:
    """A v6 rollback can still read its timing and diagnostics without the new keys."""
    try:
        path = state_path()
    except FileNotFoundError:
        return PricingAutoUpdate()
    state = _read_state_file(path)
    claude = _read_state_file(path.with_name(_CLAUDE_STATE_FILE))
    attempt = claude.claude_last_attempt
    if attempt and (not state.last_attempt or state.last_attempt.started_at != attempt.started_at):
        attempt = None  # Never pair an old outcome with a newer download.
    return state.model_copy(update={
        "claude_last_attempt": attempt, "claude_last_success_at": claude.claude_last_success_at,
    })


def _update(change: Callable[[PricingAutoUpdate], PricingAutoUpdate | None]) -> PricingAutoUpdate:
    """Read, change and write the state as one step in this process; a change returning None writes nothing."""
    with _state_lock:
        state = read_state()
        changed = change(state)
        if changed is None:
            return state
        _write(state_path(), changed.model_dump_json(include=_CODEX_FIELDS, indent=2) + "\n")
        if changed.claude_last_attempt != state.claude_last_attempt:
            try:
                path = state_path().with_name(_CLAUDE_STATE_FILE)
                _write(path, changed.model_dump_json(include=_CLAUDE_FIELDS) + "\n")
            except OSError as exc:
                # The shared attempt is durable. Auxiliary diagnostics must not prevent the fetch.
                logger.warning("Could not save Claude refresh diagnostics: %s", type(exc).__name__)
        return changed


def _begin_attempt(started: datetime, early: _EarlyReason) -> str | None:
    """Check the durable clock before doing any catalog I/O for an early retry."""
    reason = None

    def begin(state: PricingAutoUpdate) -> PricingAutoUpdate | None:
        nonlocal reason
        last = state.last_attempt.started_at if state.last_attempt is not None else None
        if last is not None and started - MIN_ATTEMPT_INTERVAL < last <= started:
            return None
        reason = early(state) if last and started - CHECK_INTERVAL < last <= started else "daily"
        if not reason:
            return None
        attempt = PricingRefreshAttempt(started_at=started)
        return state.model_copy(update={"last_attempt": attempt, "claude_last_attempt": attempt})

    _update(begin)
    return reason


def _end_attempt(started: datetime, replies: _Replies) -> None:
    """Record how the attempt that started at ``started`` ended, unless a later one replaced it meanwhile."""

    def end(state: PricingAutoUpdate) -> PricingAutoUpdate | None:
        if state.last_attempt is None or state.last_attempt.started_at != started:
            return None
        finished = utc_now()
        codex = replies.codex.diagnostics
        claude = replies.claude.diagnostics
        return state.model_copy(update={
            "last_attempt": PricingRefreshAttempt.ended(started, codex),
            "last_success_at": finished if codex.error is None else state.last_success_at,
            "claude_last_attempt": PricingRefreshAttempt.ended(started, claude),
            "claude_last_success_at": finished if claude.error is None else state.claude_last_success_at,
        })

    _update(end)


# ---------------------------------------------------------------- the reply


class _Reply(BaseModel):
    """What the child replies, checked by the parent before anything of it is kept or logged.

    ``diagnostics`` is what the attempt records, checked by the model the state shares.
    The reply's own: ``version``, the catalog in use after a refresh that did not fail,
    and ``skipped_models``, the models left out by name (at most SKIPPED_REPORTED, in
    name order; ``diagnostics.skipped`` counts all of them by reason).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    diagnostics: PricingRefreshDiagnostics
    version: str | None = Field(min_length=1)
    skipped_models: dict[_ModelName, CatalogSkipReason] = Field(max_length=SKIPPED_REPORTED)

    @model_validator(mode="after")
    def validate_reply(self) -> _Reply:
        outcome = self.diagnostics.outcome
        if outcome is None or (outcome == "failed") == (self.version is not None):
            raise ValueError("a refresh replies how it ended: failed with no version, or else the version in use")
        named = Counter(self.skipped_models.values())
        if any(self.diagnostics.skipped.get(why, 0) < count for why, count in named.items()):
            raise ValueError("the models named left out are counted")
        return self


class _Replies(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    codex: _Reply
    claude: _Reply


_REPLY_KEYS = set(_Replies.model_fields)


# ---------------------------------------------------------------- child side


def _reportable(model: str | None) -> str | None:
    """``model`` when it may be reported: made of the characters model names use."""
    return model if model is not None and _MODEL_NAME.fullmatch(model) else None


async def _fetch(url: str) -> bytes:
    """The table's bytes: the whole request within DOWNLOAD_SECONDS, at most MAX_TABLE_BYTES.

    Each chunk is held against what is left of the size budget before it is kept;
    the body is asked for and received uncompressed, so nothing is decoded first.
    Proxies come from the environment.
    """
    async with asyncio.timeout(DOWNLOAD_SECONDS), httpx.AsyncClient(
        timeout=httpx.Timeout(DOWNLOAD_SECONDS, connect=15.0), follow_redirects=False, headers=_HEADERS,
    ) as client, client.stream("GET", url) as response:
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise CatalogRejected("http", "an encoded body although asked for an uncompressed one")
        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(chunk) > MAX_TABLE_BYTES - len(body):
                raise CatalogRejected("too_large", f"more than {MAX_TABLE_BYTES} bytes")
            body += chunk
    return bytes(body)


def _download(url: str) -> bytes:
    return asyncio.run(_fetch(url))


def _failed(exc: Exception) -> dict[str, Any]:
    """The reply for a failed refresh: its code, and what the code may name; never a message."""
    if isinstance(exc, CatalogRejected):
        return _reply("failed", error=exc.code, error_model=_reportable(exc.model), skipped_models=exc.skipped_models)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return _reply("failed", error="timeout")
    if isinstance(exc, httpx.ProxyError) or (isinstance(exc, ImportError) and "socksio" in str(exc)):
        return _reply("failed", error="proxy")
    if isinstance(exc, httpx.ConnectError):
        return _reply("failed", error="connect")
    if isinstance(exc, httpx.HTTPStatusError):
        return _reply("failed", error="http_status", error_status=str(exc.response.status_code))
    if isinstance(exc, httpx.HTTPError):
        return _reply("failed", error="http")
    if isinstance(exc, ValueError):  # the body is not JSON, or not UTF-8
        return _reply("failed", error="structure")
    if isinstance(exc, OSError):
        return _reply("failed", error="write")
    return _reply("failed", error="other")


def _reply(outcome: str, *, version: str | None = None, error: str | None = None, error_model: str | None = None,
           error_status: str | None = None, skipped_models: dict[str, CatalogSkipReason] | None = None,
           ) -> dict[str, Any]:
    """The reply as the parent checks it: the models left out counted by reason, and named
    when made of model-name characters."""
    skipped_models = skipped_models or {}
    named = [(name, why) for name, why in sorted(skipped_models.items()) if _reportable(name)]
    diagnostics = PricingRefreshDiagnostics(
        outcome=outcome, error=error, error_model=error_model, error_status=error_status,
        skipped=dict(Counter(skipped_models.values())),
    )
    return _Reply(
        diagnostics=diagnostics, version=version, skipped_models=dict(named[:SKIPPED_REPORTED]),
    ).model_dump(mode="json")


def _refresh_codex(table: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    choice = choose_catalog()
    merged, skipped = build_catalog(table, base=bundled_catalog(), current=choice.catalog, fetched_at=now)
    if content_key(merged) != content_key(choice.catalog):
        write_catalog(merged, local_catalog_path())
        return _reply("updated", version=merged.version, skipped_models=skipped)
    # The same prices checked again: the catalog keeps its version, so no new one comes into use
    # (codex_usage_pricer), and only its check dates move.
    write_catalog(merged.model_copy(update={"version": choice.catalog.version}), local_catalog_path())
    return _reply("unchanged", version=choice.catalog.version, skipped_models=skipped)


def _refresh_claude(table: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    history = claude_tariff.history()
    current = PricingClaudeCatalog.model_validate(history.catalog_at(now.timestamp()))
    merged, skipped = claude_litellm.build_catalog(
        table, base=claude_pricing.bundled_catalog(), current=current, fetched_at=now,
    )
    if not history.invalid and claude_litellm.content_key(merged) == claude_litellm.content_key(current):
        return _reply("unchanged", version=current.version, skipped_models=skipped)
    last = parse_utc(history.latest.get("in_use_from"))
    if last is not None and now <= last:
        raise CatalogRejected("structure", "a new catalog cannot predate the one in use")
    claude_pricing.save_catalog(merged, clock=utc_now)
    return _reply("updated", version=merged.version, skipped_models=skipped)


def refresh_catalog(url: str, *, download: Callable[[str], bytes] = _download) -> dict[str, Any]:
    """Download and decode once. Each provider owns its checks, publication and result."""
    try:
        table = decode_table(download(url))
    except Exception as exc:
        failure = _failed(exc)
        return {"codex": failure, "claude": failure}

    results = {}
    for name, refresh in (("codex", _refresh_codex), ("claude", _refresh_claude)):
        try:
            results[name] = refresh(table, utc_now())
        except Exception as exc:
            results[name] = _failed(exc)
    return results


def child_main() -> None:
    """One request on stdin, one reply on stdout, whatever goes wrong: no traceback reaches stderr."""
    try:
        reply = refresh_catalog(json.loads(sys.stdin.buffer.read())["url"])
    except Exception:  # the request itself was unreadable; refresh_catalog replies its own failures
        failure = _reply("failed", error="other")
        reply = {"codex": failure, "claude": failure}
    json.dump(reply, sys.stdout, separators=(",", ":"))


# ---------------------------------------------------------------- parent side


def _checked(reply: dict[str, Any]) -> _Replies:
    """The child's reply, as ``refresh_catalog`` writes it (raises OneShotChildError)."""
    try:
        return _Replies.model_validate(reply, strict=True)
    except ValidationError:  # its text would quote the reply
        raise OneShotChildError(f"{_WHAT} returned a malformed result", kind="malformed") from None


def _child_failed(exc: OneShotChildError) -> _Replies:
    # The message may quote the child's stderr, where an exception can name the proxy URL
    # with its credentials: only the kind is logged, and nothing of it is stored.
    logger.warning("Price table refresh child failed (%s)", exc.kind)
    failure = _Reply(diagnostics=PricingRefreshDiagnostics(outcome="failed", error="child"),
                     version=None, skipped_models={})
    return _Replies(codex=failure, claude=failure)


def _described(diagnostics: PricingRefreshDiagnostics) -> str:
    """A failure in fixed words, with the model or status it named (both checked)."""
    model, status = diagnostics.error_model, diagnostics.error_status
    named = f" ({model})" if model else f" (HTTP {status})" if status else ""
    return _DESCRIPTIONS[diagnostics.error] + named


def refresh_reason(choice: PricingCatalogChoice, unpriced_models: Iterable[str], *, now: datetime) -> str | None:
    """Why the catalog in use should be refreshed now, or None.

    A configured catalog is never refreshed. Otherwise: a local file that could not
    be used, a model or tier the catalog lacks (a model it names as unpriced does
    not count), or a catalog not checked within CHECK_INTERVAL.
    """
    if choice.origin in ("explicit", "env"):
        return None
    if choice.local_problem is not None:
        return f"local {choice.local_problem}"
    catalog = choice.catalog
    named_unpriced = {entry.model for entry in catalog.unpriced_models}
    if any(resolve_model(model, catalog) not in named_unpriced for model in unpriced_models):
        return "unpriced"
    if now - catalog.verified_at >= CHECK_INTERVAL:
        return "stale"
    return None


def _start_child() -> AbstractAsyncContextManager[OneShotChild]:
    return one_shot_child.started(__name__, what=_WHAT)


async def _attempt(early: _EarlyReason) -> tuple[datetime, str, _Replies] | None:
    """Reserve one due attempt. The child context also reaps it on cancellation."""
    started = utc_now()
    reason = await asyncio.to_thread(_begin_attempt, started, early)
    if reason is None:
        return None
    try:
        async with _start_child() as child:
            reply = await child.reply({"url": TABLE_URL}, _REPLY_KEYS, timeout=CHILD_TIMEOUT_SECONDS)
            return started, reason, _checked(reply)
    except OneShotChildError as exc:
        return started, reason, _child_failed(exc)


async def _refresh(early: _EarlyReason) -> None:
    attempt = await _attempt(early)
    if attempt is None:
        return
    started, reason, replies = attempt
    await asyncio.to_thread(_end_attempt, started, replies)
    _log_result("Codex", reason, replies.codex)
    _log_result("Claude", reason, replies.claude)


def _log_result(provider: str, reason: str, reply: _Reply) -> None:
    diagnostics = reply.diagnostics
    if diagnostics.skipped:
        logger.warning(
            "%s price table refresh left out models whose input bands the catalog cannot take as listed: %s; named: %s",
            provider, ", ".join(f"{count} {why}" for why, count in sorted(diagnostics.skipped.items())),
            ", ".join(f"{model} ({why})" for model, why in reply.skipped_models.items()) or "none",
        )
    if diagnostics.error is None:
        logger.info("%s price table refresh (%s): %s %s", provider, reason, diagnostics.outcome, reply.version)
    else:
        logger.warning("%s price table refresh (%s) failed, the catalog in use stays: %s: %s",
                       provider, reason, diagnostics.error, _described(diagnostics))


# One loop runs the API. A separate loop in a test owns its own task.
_task: asyncio.Task[None] | None = None


def _current() -> asyncio.Task[None] | None:
    if _task is not None and _task.get_loop() is asyncio.get_running_loop():
        return _task
    return None


async def _run(early: _EarlyReason) -> None:
    try:
        await _refresh(early)
    except Exception as exc:  # a background task: nobody awaits it, so the failure is logged here
        # Its type only: a state file error quotes paths, and a message may quote anything.
        logger.error("Price table refresh (background) broke: %s", type(exc).__name__)


def request_refresh(
    choice: PricingCatalogChoice | None, unpriced_models: Iterable[str], *, now: datetime,
    claude_models: Iterable[str] = (),
) -> None:
    """Schedule one nonblocking check from an account or the usage overview.

    An overview only has ledger amounts, so it can defer reading the catalogs
    until an early retry actually needs to examine them.
    """
    if os.environ.get("AITEAM_PRICING_CATALOG") or (choice and choice.origin in ("explicit", "env")):
        return

    def early(state: PricingAutoUpdate) -> str | None:
        reason = refresh_reason(choice or choose_catalog(), unpriced_models, now=now)
        if reason:
            return reason
        prices = claude_tariff.history()
        if prices.invalid:
            return "local Claude catalog invalid"
        excluded = {row["model"] for row in prices.latest["unpriced_models"]}
        if any(model not in excluded for model in claude_models):
            return "unpriced Claude request"
        if now - claude_pricing.last_checked(prices, state.claude_last_success_at) >= CHECK_INTERVAL:
            return "stale Claude catalog"
        return None

    global _task
    current = _current()
    if current is None or current.done():
        _task = asyncio.create_task(_run(early), name="pricing-refresh")


async def stop_refresh() -> None:
    """Cancel the refresh running on this loop: its child is killed at once and reaped.

    Wait at most STOP_SECONDS for reaping. A concurrent shutdown waits for
    the same cleanup instead of cancelling the child's reaping a second time.
    """
    task = _current()
    if task is None or task.done():
        return
    if not task.cancelling():
        task.cancel()
    _, pending = await asyncio.wait({task}, timeout=STOP_SECONDS)
    if pending:
        logger.warning("Price table refresh still stopping after %.1fs", STOP_SECONDS)
