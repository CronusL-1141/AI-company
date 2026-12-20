"""Settle one batch in the same write transaction as the import's progress.

A source and UTC quarter are indivisible. Compare all models and tiers together,
including any locally known aliases of a Claude Code transcript.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator

from sqlalchemy import or_, select
from sqlalchemy.engine import Connection

from aiteam.backports import batched
from aiteam.clock import parse_utc, to_naive_utc
from aiteam.storage.models import AgentModel
from aiteam.storage.partition import claude_agent_source, claude_source
from aiteam.storage.usage_displacement import recorded_claude_aliases
from aiteam.sync.changelog import suppressed
from aiteam.types import HarnessId, PricingUsageTransferRow

BATCH_SIZE = 5_000
_LOOKUP_SIZE = 400
_Quarter = tuple[str, int]
_Cells = dict[_Quarter, list[PricingUsageTransferRow]]


def batches(rows: list[PricingUsageTransferRow]) -> Iterator[_Cells]:
    """Keep every line of a quarter together even if the file interleaves them."""
    cells: _Cells = defaultdict(list)
    for row in rows:
        source = row.session if row.harness == HarnessId.CODEX else claude_source(row.session, row.agent)
        cells[source, row.bucket].append(row)
    batch, size = {}, 0
    for key, group in cells.items():
        if size and size + len(group) > BATCH_SIZE:
            yield batch
            batch, size = {}, 0
        batch[key] = group
        size += len(group)
    yield batch  # an empty export still registers a computer


def _known_sources(conn: Connection, cells: _Cells) -> dict[str, list[str]]:
    """An existing agent is preferable to a portable key. Check older IDs as well."""
    transcripts = {key: group[0].session for (key, _), group in cells.items()
                   if group[0].harness == HarnessId.CLAUDE_CODE}
    known: dict[str, list[str]] = defaultdict(list)
    for chunk in batched(set(transcripts.values()), _LOOKUP_SIZE):
        rows = conn.execute(select(
            AgentModel.id, AgentModel.session_id, AgentModel.role, AgentModel.cc_tool_use_id,
        ).where(
            AgentModel.session_id.in_(chunk),
            or_(AgentModel.harness == HarnessId.CLAUDE_CODE, AgentModel.harness.is_(None)),
        ).order_by(AgentModel.created_at, AgentModel.id))
        for source_id, *identity in rows:
            portable = claude_agent_source(*identity)
            if portable:
                known[portable].append(source_id)
    for portable, sources in recorded_claude_aliases(conn, transcripts).items():
        # A skipped sync ID is evidence of an existing quarter, not a local agent.
        if not known[portable]:
            known[portable].append(portable)
        known[portable].extend(sources)
    return known


def _occupants(conn: Connection, keys: dict[_Quarter, _Quarter]) -> dict[_Quarter, dict[str, int]]:
    """Indexed lookups on both ledgers. Charges can arrive just before their usage."""
    result: dict[_Quarter, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for chunk in batched(keys, _LOOKUP_SIZE):
        placeholders = ",".join("(?,?)" for _ in chunk)
        rows = conn.exec_driver_sql(f"""
            WITH wanted(source_id, bucket_epoch) AS (VALUES {placeholders})
            SELECT source_id, bucket_epoch, origin_node, requests
              FROM wanted JOIN usage_time_buckets USING (source_id, bucket_epoch)
            UNION ALL
            SELECT source_id, bucket_epoch, origin_node, 0
              FROM wanted JOIN pricing_usage_buckets USING (source_id, bucket_epoch)
        """, tuple(item for pair in chunk for item in pair))
        for source, bucket, origin, requests in rows:
            result[keys[source, bucket]][origin] += requests
    return result


def _choose(conn: Connection, cells: _Cells, origin: str) -> tuple[list[tuple], list[tuple], int, int]:
    known = _known_sources(conn, cells)
    keys = {(alias, bucket): (key, bucket) for key, bucket in cells for alias in [key, *known.get(key, ())]}
    current = _occupants(conn, keys)
    replace, accepted = [], []
    added = existing = 0
    for (key, bucket), group in cells.items():
        owners = current.get((key, bucket), {})
        requests = sum(row.requests for row in group)
        if any(owner != origin for owner in owners):
            existing += requests
            continue
        if origin in owners:
            replace.extend((alias, bucket, origin) for alias in [key, *known.get(key, ())])
        overlap = min(owners.get(origin, 0), requests)
        existing += overlap
        added += requests - overlap
        source = known[key][0] if key in known else key
        accepted.extend((source, row) for row in group)
    return replace, accepted, added, existing


def _store(
    conn: Connection, rows: list[tuple[str, PricingUsageTransferRow]], project_ids: list[str], origin: str,
) -> None:
    usage, amounts = [], []
    for source, row in rows:
        key = (source, row.bucket, row.model, row.tier)
        project = project_ids[row.project] if row.project is not None else None
        written = to_naive_utc(parse_utc(row.measured_at))
        usage.append((*key, row.input_tokens, row.output_tokens, row.cache_creation_tokens, row.cache_read_tokens,
                      row.requests, row.harness, project, written.isoformat(" ", timespec="microseconds"), origin))
        if row.priced_requests is not None:
            amounts.append((*key, row.amount_pico_usd, row.priced_requests, row.assumed_tier_requests, origin))
    if usage:
        conn.exec_driver_sql("""
            INSERT INTO usage_time_buckets
            (source_id, bucket_epoch, model, service_tier, input_tokens, output_tokens, cache_creation_tokens,
             cache_read_tokens, requests, harness, project_id, measured_at, origin_node)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, usage)
    if amounts:
        conn.exec_driver_sql("""
            INSERT INTO pricing_usage_buckets
            (source_id, bucket_epoch, model, service_tier, amount_pico_usd, priced_requests, assumed_tier_requests,
             origin_node) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, amounts)


def install_cells(conn: Connection, cells: _Cells, project_ids: list[str], origin: str) -> tuple[int, int]:
    """Called under BEGIN IMMEDIATE. Never propagate a file transfer as a sync edit."""
    replace, accepted, added, existing = _choose(conn, cells, origin)
    with suppressed(conn):
        if replace:
            for table in ("pricing_usage_buckets", "usage_time_buckets"):
                conn.exec_driver_sql(
                    f"DELETE FROM {table} WHERE source_id=? AND bucket_epoch=? AND origin_node=?", replace,
                )
        _store(conn, accepted, project_ids, origin)
    return added, existing
