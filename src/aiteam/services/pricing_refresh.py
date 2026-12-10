"""On-demand refresh of the price catalog from LiteLLM's public price table (task 79ba5f70).

No timer and no daemon. ``request_refresh`` is called by a read that met a price
gap, a catalog 30 days old or a local catalog file it could not use; it returns at
once. The refresh runs as a background task on the event loop: one at a time, at
most one attempt per 6 hours (failures count), never while the user has turned it
off or a catalog is configured (``AITEAM_PRICING_CATALOG``). A one-shot child
(aiteam.one_shot_child) downloads the table, maps, merges and checks it
(services.pricing_litellm) and writes the result atomically into the data
directory; the parent records the attempt in ``fetch-state.json`` beside it. Later
reads price with it (services.pricing.choose_catalog); the read that triggered the
refresh keeps the catalog it had.

The API owns the refresh: ``stop_refresh`` cancels it and kills its child, at the
lifespan exit, on the HTTP shutdown path and when the switch is turned off. The
switch is saved under the gate in which a refresh checks it, records its attempt
and starts its child, so no child starts once the switch is saved off.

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
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aiteam import one_shot_child
from aiteam.atomic_write import write_text_atomically
from aiteam.clock import utc_now
from aiteam.one_shot_child import OneShotChild, OneShotChildError
from aiteam.services.pricing import (
    PRICE_VERIFICATION_MAX_AGE,
    bundled_catalog,
    choose_catalog,
    local_catalog_path,
    resolve_model,
)
from aiteam.services.pricing_litellm import CatalogRejected, build_catalog, content_key, decode_table
from aiteam.types import (
    REFRESH_MODEL_NAME_PATTERN,
    CatalogRefreshError,
    CatalogSkipReason,
    PricingAutoUpdate,
    PricingCatalog,
    PricingCatalogChoice,
    PricingRefreshAttempt,
    PricingRefreshDiagnostics,
)

logger = logging.getLogger(__name__)

TABLE_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
MIN_ATTEMPT_INTERVAL = timedelta(hours=6)
# A catalog in use this old is refreshed, as old applied rates are flagged (services.pricing).
MAX_CATALOG_AGE = PRICE_VERIFICATION_MAX_AGE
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
    "structure": "the table was not in the expected format, or listed no usable OpenAI chat model",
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


def read_state() -> PricingAutoUpdate:
    """The stored switch and last attempt; defaults (switched on, never tried) when absent or unreadable."""
    try:
        return PricingAutoUpdate.model_validate_json(state_path().read_bytes())
    except FileNotFoundError:
        return PricingAutoUpdate()
    except (OSError, ValueError) as exc:
        logger.warning("Price refresh state unreadable, using the defaults: %s", type(exc).__name__)
        return PricingAutoUpdate()


def _update(change: Callable[[PricingAutoUpdate], PricingAutoUpdate | None]) -> PricingAutoUpdate:
    """Read, change and write the state as one step in this process; a change returning None writes nothing."""
    with _state_lock:
        state = read_state()
        changed = change(state)
        if changed is None:
            return state
        _write(state_path(), changed.model_dump_json(indent=2) + "\n")
        return changed


def _begin_attempt(started: datetime) -> bool:
    """Record an attempt starting at ``started`` when the switch is on and the last one is old enough."""
    attempt = PricingRefreshAttempt(started_at=started)

    def begin(state: PricingAutoUpdate) -> PricingAutoUpdate | None:
        last = state.last_attempt.started_at if state.last_attempt is not None else None
        if not state.enabled or (last is not None and started - MIN_ATTEMPT_INTERVAL < last <= started):
            return None
        return state.model_copy(update={"last_attempt": attempt})

    return _update(begin).last_attempt is attempt


def _end_attempt(started: datetime, diagnostics: PricingRefreshDiagnostics) -> None:
    """Record how the attempt that started at ``started`` ended, unless a later one replaced it meanwhile."""

    def end(state: PricingAutoUpdate) -> PricingAutoUpdate | None:
        if state.last_attempt is None or state.last_attempt.started_at != started:
            return None
        success = utc_now() if diagnostics.error is None else state.last_success_at
        attempt = PricingRefreshAttempt.ended(started, diagnostics)
        return state.model_copy(update={"last_attempt": attempt, "last_success_at": success})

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
    version: str | None = Field(default=None, min_length=1)
    skipped_models: dict[_ModelName, CatalogSkipReason] = Field(default_factory=dict, max_length=SKIPPED_REPORTED)

    @model_validator(mode="after")
    def validate_reply(self) -> _Reply:
        outcome = self.diagnostics.outcome
        if outcome is None or (outcome == "failed") == (self.version is not None):
            raise ValueError("a refresh replies how it ended: failed with no version, or else the version in use")
        named = Counter(self.skipped_models.values())
        if any(self.diagnostics.skipped.get(why, 0) < count for why, count in named.items()):
            raise ValueError("the models named left out are counted")
        return self


_REPLY_KEYS = set(_Reply.model_fields)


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


def refresh_catalog(url: str, *, download: Callable[[str], bytes] = _download) -> dict[str, Any]:
    """Blocking, in the child: fetch, build and check the catalog, and write it when it is new.

    Replies a ``_Reply`` whose outcome is ``updated`` (written), ``unchanged`` (prices
    the same as the catalog in use, which is not yet due for a refresh: nothing
    written) or ``failed`` (nothing written; the error code says why). The models
    whose entry was left out are counted by reason, and named, on success and on
    failure alike.
    """
    try:
        table = decode_table(download(url))
        choice = choose_catalog()
        now = utc_now()
        merged, skipped_models = build_catalog(table, base=bundled_catalog(), current=choice.catalog, fetched_at=now)
        if content_key(merged) == content_key(choice.catalog) and now - choice.catalog.verified_at < MAX_CATALOG_AGE:
            return _reply("unchanged", version=choice.catalog.version, skipped_models=skipped_models)
        write_catalog(merged, local_catalog_path())
        return _reply("updated", version=merged.version, skipped_models=skipped_models)
    except Exception as exc:  # every failure is a reply: the parent records it and keeps the catalog
        return _failed(exc)


def child_main() -> None:
    """One request on stdin, one reply on stdout, whatever goes wrong: no traceback reaches stderr."""
    try:
        reply = refresh_catalog(json.loads(sys.stdin.buffer.read())["url"])
    except Exception:  # the request itself was unreadable; refresh_catalog replies its own failures
        reply = _reply("failed", error="other")
    json.dump(reply, sys.stdout, separators=(",", ":"))


# ---------------------------------------------------------------- parent side


def _checked(reply: dict[str, Any]) -> _Reply:
    """The child's reply, as ``refresh_catalog`` writes it (raises OneShotChildError)."""
    try:
        return _Reply.model_validate(reply, strict=True)
    except ValidationError:  # its text would quote the reply
        raise OneShotChildError(f"{_WHAT} returned a malformed result", kind="malformed") from None


def _child_failed(exc: OneShotChildError) -> _Reply:
    # The message may quote the child's stderr, where an exception can name the proxy URL
    # with its credentials: only the kind is logged, and nothing of it is stored.
    logger.warning("Price table refresh child failed (%s)", exc.kind)
    return _Reply(diagnostics=PricingRefreshDiagnostics(outcome="failed", error="child"))


def _described(diagnostics: PricingRefreshDiagnostics) -> str:
    """A failure in fixed words, with the model or status it named (both checked)."""
    model, status = diagnostics.error_model, diagnostics.error_status
    named = f" ({model})" if model else f" (HTTP {status})" if status else ""
    return _DESCRIPTIONS[diagnostics.error] + named


def refresh_reason(choice: PricingCatalogChoice, unpriced_models: Iterable[str], *, now: datetime) -> str | None:
    """Why the catalog in use should be refreshed now, or None.

    A configured catalog is never refreshed. Otherwise: a local file that could not
    be used, a model or tier the catalog lacks (a model it names as unpriced does
    not count), or a catalog verified MAX_CATALOG_AGE ago.
    """
    if choice.origin in ("explicit", "env"):
        return None
    if choice.local_problem is not None:
        return f"local {choice.local_problem}"
    catalog = choice.catalog
    named_unpriced = {entry.model for entry in catalog.unpriced_models}
    if any(resolve_model(model, catalog) not in named_unpriced for model in unpriced_models):
        return "unpriced"
    if now - catalog.verified_at >= MAX_CATALOG_AGE:
        return "stale"
    return None


def _start_child() -> AbstractAsyncContextManager[OneShotChild]:
    return one_shot_child.started(__name__, what=_WHAT)


async def _attempt(gate: asyncio.Lock) -> tuple[datetime, _Reply] | None:
    """One attempt, when one is due: its start and the child's reply; None when not due.

    Under ``gate``: the switch and the spacing are checked, the attempt recorded and
    the child started. Leaving kills a child still running (a cancelled task included).
    """
    async with AsyncExitStack() as stack:
        async with gate:
            started = utc_now()
            if not await asyncio.to_thread(_begin_attempt, started):
                return None
            try:
                child = await stack.enter_async_context(_start_child())
            except OneShotChildError as exc:
                return started, _child_failed(exc)
        try:
            return started, _checked(await child.reply({"url": TABLE_URL}, _REPLY_KEYS, timeout=CHILD_TIMEOUT_SECONDS))
        except OneShotChildError as exc:
            return started, _child_failed(exc)


async def _refresh(gate: asyncio.Lock, reason: str) -> None:
    attempt = await _attempt(gate)
    if attempt is None:
        return
    started, reply = attempt
    diagnostics = reply.diagnostics
    await asyncio.to_thread(_end_attempt, started, diagnostics)
    if diagnostics.skipped:
        logger.warning(
            "Price table refresh left out models whose input bands the catalog cannot take as listed: %s; named: %s",
            ", ".join(f"{count} {why}" for why, count in sorted(diagnostics.skipped.items())),
            ", ".join(f"{model} ({why})" for model, why in reply.skipped_models.items()) or "none",
        )
    if diagnostics.error is None:
        logger.info("Price table refresh (%s): %s %s", reason, diagnostics.outcome, reply.version)
    else:
        logger.warning("Price table refresh (%s) failed, the catalog in use stays: %s: %s",
                       reason, diagnostics.error, _described(diagnostics))


class _Refresher:
    """The refresh on one event loop: at most one task, and the gate the switch shares with it."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.gate = asyncio.Lock()
        self.task: asyncio.Task[None] | None = None


# One loop runs the API; a test's new loop starts afresh.
_refresher: _Refresher | None = None


def _current() -> _Refresher | None:
    """The running loop's refresher, if it has one."""
    loop = asyncio.get_running_loop()
    return _refresher if _refresher is not None and _refresher.loop is loop else None


def _here() -> _Refresher:
    """The running loop's refresher, made on first use."""
    global _refresher
    current = _current()
    if current is None:
        current = _refresher = _Refresher(asyncio.get_running_loop())
    return current


async def _run(gate: asyncio.Lock, reason: str) -> None:
    try:
        await _refresh(gate, reason)
    except Exception as exc:  # a background task: nobody awaits it, so the failure is logged here
        # Its type only: a state file error quotes paths, and a message may quote anything.
        logger.error("Price table refresh (%s) broke: %s", reason, type(exc).__name__)


def request_refresh(choice: PricingCatalogChoice, unpriced_models: Iterable[str], *, now: datetime) -> None:
    """Start a refresh in the background when one is due; never waits for it.

    Call on the event loop. The switch and the 6-hour spacing are checked by the
    background task, so a read pays only for ``refresh_reason``.
    """
    reason = refresh_reason(choice, unpriced_models, now=now)
    if reason is None:
        return
    refresher = _here()
    if refresher.task is None or refresher.task.done():
        refresher.task = refresher.loop.create_task(_run(refresher.gate, reason), name="pricing-refresh")


async def stop_refresh() -> None:
    """Cancel the refresh running on this loop: its child is killed at once and reaped.

    Waits at most STOP_SECONDS for the reaping; the kill does not wait for it. A stop
    made while another is under way (the switch turned off as the API shuts down)
    cancels nothing more, which would cut the reaping short, and waits for the same.
    """
    refresher = _current()
    task = refresher.task if refresher is not None else None
    if task is None or task.done():
        return
    if not task.cancelling():
        task.cancel()
    _, pending = await asyncio.wait({task}, timeout=STOP_SECONDS)
    if pending:
        logger.warning("Price table refresh still stopping after %.1fs", STOP_SECONDS)


async def auto_update_state() -> PricingAutoUpdate:
    return await asyncio.to_thread(read_state)


async def set_enabled(enabled: bool) -> PricingAutoUpdate:
    """Save the switch (raises OSError); off also stops a refresh under way in this process."""
    async with _here().gate:  # a refresh checks the switch and starts its child under it
        state = await asyncio.to_thread(_update, lambda current: current.model_copy(update={"enabled": enabled}))
    if not enabled:
        await stop_refresh()
    return state
