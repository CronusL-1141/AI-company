"""Repricing the shown cycles off the event loop, once per state (task 79ba5f70).

The estimate reader passes the cycles it shows; those its samples left with
unpriced requests are repriced at the current catalog (services.plan_repricing) in
a one-shot child (aiteam.one_shot_child) that reads their samples in one
read transaction. Its reply is checked whole before it is used (``_accepted``). The
result is remembered in this process, one per account, keyed by the sample
fingerprint, the cycles and the catalog: the same state is computed once, and a new
sample, anchor or catalog computes it again; only the computation started last may
replace what is remembered. Nothing is written, and sampling never waits for it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Mapping
from typing import Any

from aiteam import one_shot_child
from aiteam.clock import parse_utc
from aiteam.one_shot_child import OneShotChildError
from aiteam.services.plan_repricing import needs_repricing, reprice_cycle
from aiteam.services.plan_summary import CycleState, order_key, window_key
from aiteam.services.pricing import catalog_digest
from aiteam.storage import plan_summary_store as summary_store
from aiteam.storage.partition import driver_sql
from aiteam.sync import context as sync_context
from aiteam.types import PlanCycleKey, PricingCatalog, PricingPlanRepricing, PricingPlanSnapshot

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30.0
# How long an estimate read waits for repricing, children and summary re-reads
# together, from the read's start; past it the read keeps the samples' estimates
# while a child still running finishes for the next read.
DEADLINE_SECONDS = 30.0
# Reads per estimate: a child that read other samples or another catalog than the
# summary and the request describe (``RepricingStale``) makes the reader read the
# summary again, at most this often.
ATTEMPTS = 3

_Cycle = tuple[str, int, str, str]  # a PlanCycleKey and the cycle's anchor sample ID
_Key = tuple[tuple[int, str | None], tuple[_Cycle, ...], str]


class RepricingStale(Exception):  # noqa: N818 - a signal to read again, not a failure
    """The child read other samples or another catalog than asked: read the summary again."""


# ---------------------------------------------------------------- child side


def _cycle_samples(
    connection: sqlite3.Connection, account_key: str, mine: str, params: tuple[str, ...],
    limit_id: str, window: int, baseline_id: str,
) -> list[PricingPlanSnapshot]:
    """The window's samples from the cycle's anchor sample on, in ``order_key`` order."""
    rows = connection.execute(
        f"SELECT payload FROM account_plan_price_snapshots WHERE account_key = ? AND {mine} "  # noqa: S608
        "AND observed_at >= (SELECT observed_at FROM account_plan_price_snapshots WHERE id = ?)",
        (account_key, *params, baseline_id),
    ).fetchall()
    samples = [snapshot for snapshot in (PricingPlanSnapshot.model_validate_json(payload) for (payload,) in rows)
               if window_key(snapshot) == (limit_id, window)]
    if not any(snapshot.snapshot_id == baseline_id for snapshot in samples):
        raise ValueError(f"cycle anchor {baseline_id} is not a sample of this window")
    return sorted(samples, key=order_key)


def compute_repricing(connection: sqlite3.Connection, request: dict[str, Any]) -> dict[str, Any]:
    """Reprice each requested cycle at the request's catalog; runs in the child.

    Every read is one snapshot of the database, and ``fingerprint`` names it.
    """
    catalog = PricingCatalog.model_validate(request["catalog"])
    account_key = request["account_key"]
    mine, params = driver_sql(None if request["origins"] is None else tuple(request["origins"]))
    connection.execute("BEGIN")  # one read transaction: the fingerprint and every cycle's samples
    try:
        own_rows = f"FROM account_plan_price_snapshots WHERE account_key = ? AND {mine}"
        (count,) = connection.execute(f"SELECT count(*) {own_rows}", (account_key, *params)).fetchone()  # noqa: S608
        last = connection.execute(
            f"SELECT id {own_rows} ORDER BY observed_at DESC, id DESC LIMIT 1", (account_key, *params),  # noqa: S608
        ).fetchone()
        groups = [(limit_id, window, kind, baseline_at, baseline_id,
                   _cycle_samples(connection, account_key, mine, params, limit_id, window, baseline_id))
                  for limit_id, window, kind, baseline_id, baseline_at in request["cycles"]]
    finally:
        connection.rollback()
    return {
        "fingerprint": [count, last[0] if last else None],
        "catalog_sha256": catalog_digest(catalog),
        "cycles": [[limit_id, window, kind, baseline_id,
                    reprice_cycle(samples, (parse_utc(baseline_at), baseline_id), catalog).model_dump(mode="json")]
                   for limit_id, window, kind, baseline_at, baseline_id, samples in groups],
    }


def child_main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    connection = summary_store.open_read_only(request["db_path"])
    try:
        result = compute_repricing(connection, request)
    finally:
        connection.close()
    json.dump(result, sys.stdout, separators=(",", ":"))


# ---------------------------------------------------------------- parent side


def _parsed(result: dict[str, Any]) -> tuple[tuple[int, str | None], str, dict[_Cycle, PricingPlanRepricing]]:
    """The reply's fingerprint, catalog digest and cycles, each of the shape the child writes."""
    fingerprint = result["fingerprint"]
    if not (isinstance(fingerprint, list) and len(fingerprint) == 2):
        raise ValueError(f"fingerprint {fingerprint!r}")
    count, last_id = fingerprint
    if type(count) is not int or count < 0 or not (last_id is None if count == 0 else isinstance(last_id, str)):
        raise ValueError(f"fingerprint {fingerprint!r}")
    digest, rows = result["catalog_sha256"], result["cycles"]
    if not isinstance(digest, str) or not isinstance(rows, list):
        raise TypeError("the catalog digest is a string and the cycles a list")
    found: dict[_Cycle, PricingPlanRepricing] = {}
    for row in rows:
        if not (isinstance(row, list) and len(row) == 5):
            raise ValueError(f"cycle {row!r}")
        limit_id, window, kind, baseline_id, data = row
        cycle = (limit_id, window, kind, baseline_id)
        if (not isinstance(limit_id, str) or type(window) is not int or kind not in ("auto", "manual")
                or not isinstance(baseline_id, str) or cycle in found):
            raise ValueError(f"cycle {cycle!r}")
        found[cycle] = PricingPlanRepricing.model_validate(data)
    return (count, last_id), digest, found


def _accepted(
    result: dict[str, Any], key: _Key, cycles: Mapping[PlanCycleKey, CycleState], catalog: PricingCatalog,
) -> dict[PlanCycleKey, PricingPlanRepricing]:
    """The child's reply, checked whole before it is believed or remembered.

    A well-formed reply about other samples or another catalog than ``key`` raises
    ``RepricingStale``; any other flaw raises ``OneShotChildError`` (malformed).
    """
    try:
        fingerprint, digest, found = _parsed(result)
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise _malformed(repr(exc)) from exc
    if set(found) != set(key[1]):
        raise _malformed(f"it answers cycles {sorted(found)}, not the ones asked")
    if any(repricing.catalog_sha256 != digest for repricing in found.values()):
        raise _malformed("its cycles name another catalog than the reply")
    if (fingerprint, digest) != (key[0], key[2]):
        raise RepricingStale
    for cycle, repricing in found.items():
        if repricing.catalog_version != catalog.version:
            raise _malformed(f"cycle {cycle} names catalog {repricing.catalog_version!r}")
        if repricing.priced + repricing.unpriced > cycles[cycle[:3]].unpriced:
            raise _malformed(f"cycle {cycle} reprices more requests than its samples left unpriced")
    return {cycle[:3]: repricing for cycle, repricing in found.items()}


def _malformed(flaw: str) -> OneShotChildError:
    return OneShotChildError(f"repricing returned a malformed result: {flaw}", kind="malformed")


_Computation = asyncio.Task[dict[PlanCycleKey, PricingPlanRepricing]]
# Per (database, account): the latest result, the computation started last (the only
# one whose result may replace it), and the computations running, by state.
_remembered: dict[tuple[str, str], tuple[_Key, dict[PlanCycleKey, PricingPlanRepricing]]] = {}
_latest: dict[tuple[str, str], _Computation] = {}
_running: dict[tuple[int, str, str, _Key], _Computation] = {}


async def _compute(
    db_path: str, account_key: str, key: _Key, cycles: Mapping[PlanCycleKey, CycleState], catalog: PricingCatalog,
) -> dict[PlanCycleKey, PricingPlanRepricing]:
    origins = sync_context.own_origins()
    request = {
        "db_path": db_path, "account_key": account_key, "origins": None if origins is None else list(origins),
        "catalog": catalog.model_dump(mode="json"),
        "cycles": [[*cycle_key, cycle.baseline_id, cycle.baseline_observed_at.isoformat()]
                   for cycle_key, cycle in sorted(cycles.items())],
    }
    started = time.monotonic()
    result = await one_shot_child.run_child(
        __name__, request, {"fingerprint", "catalog_sha256", "cycles"}, what="repricing", timeout=TIMEOUT_SECONDS,
    )
    found = _accepted(result, key, cycles, catalog)
    logger.info(
        "Repriced %s… at %s (%s…): %d never-priced requests, %d priced, %d left, %.2fs",
        account_key[:8], catalog.version, key[2][:12], sum(item.priced + item.unpriced for item in found.values()),
        sum(item.priced for item in found.values()), sum(item.unpriced for item in found.values()),
        time.monotonic() - started,
    )
    return found


async def reprice_shown_cycles(
    db_url: str, account_key: str, fingerprint: tuple[int, str | None],
    shown: Mapping[PlanCycleKey, CycleState], catalog: PricingCatalog,
) -> dict[PlanCycleKey, PricingPlanRepricing]:
    """What ``catalog`` adds to each shown cycle with unpriced requests (none: not there).

    ``fingerprint`` is the price summary's (row count, latest row ID) the cycles come
    from. Concurrent callers with the same state share one child; the result of the
    computation started last is remembered until the state changes (an older one
    finishing later cannot replace it). A failure (the child cannot start, times out,
    breaks or replies malformed; an in-memory database) is logged and yields nothing,
    so the estimates keep the samples' prices; it is not remembered. Raises
    ``RepricingStale`` when the child read other samples or another catalog.
    """
    cycles = {cycle_key: cycle for cycle_key, cycle in shown.items() if needs_repricing(cycle)}
    if not cycles:
        return {}
    key: _Key = (fingerprint, tuple(sorted((*cycle_key, cycle.baseline_id) for cycle_key, cycle in cycles.items())),
                 catalog_digest(catalog))
    remembered = _remembered.get((db_url, account_key))
    if remembered is not None and remembered[0] == key:
        return remembered[1]
    db_path = summary_store.database_path(db_url)
    if db_path is None:
        logger.warning("Repricing skipped for %s…: a child cannot read an in-memory database", account_key[:8])
        return {}
    account = (db_url, account_key)
    loop = asyncio.get_running_loop()
    running_key = (id(loop), *account, key)
    task = _running.get(running_key)  # done but not yet settled: its outcome is this state's too
    if task is None:
        task = loop.create_task(_compute(db_path, account_key, key, cycles, catalog),
                                name=f"plan-repricing:{account_key[:8]}")
        _running[running_key] = task
        _latest[account] = task

        def _settle(done: _Computation, running_key=running_key) -> None:
            if _running.get(running_key) is done:
                del _running[running_key]
            failed = done.cancelled() or done.exception() is not None  # retrieved: every waiter may be gone
            if _latest.get(account) is done:
                del _latest[account]
                if not failed:
                    _remembered[account] = (key, done.result())

        task.add_done_callback(_settle)
    try:
        return await asyncio.shield(task)
    except OneShotChildError as exc:
        logger.warning("Repricing unavailable for %s…, estimates keep the samples' prices: %s", account_key[:8], exc)
        return {}
