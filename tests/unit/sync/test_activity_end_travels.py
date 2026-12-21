"""A Codex call's end, kept on its activity row, reaches the center with the row.

Tool events are no longer stored (aiteam.storage.tool_call_events); the activity page
of the center lists an edge's tool calls from the synced activity rows, so the end a
Codex call was seen at must travel with its row. The edge writes through the
repository with change capture on, its batch is read as the worker reads it, and the
center takes it in; both sides are read back through fresh connections.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine

from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.sync import ledger, upload
from aiteam.sync.intake import Intake
from aiteam.types import SyncIntakeOutcome

CENTER, EDGE = "mini-c0de", "air-ed9e"
THREAD = "01a24fba-1475-7cb0-b0dd-00000000e0d9"


def _sql(path: Path, query: str, *params) -> list[tuple]:
    con = sqlite3.connect(path)
    try:
        rows = con.execute(query, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


async def _node(path: Path, node: str, capture: int) -> StorageRepository:
    repository = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repository.init_db()
    _sql(path, f"UPDATE sync_state SET capture = {capture}, node_id = '{node}'")
    return repository


async def test_a_codex_calls_end_reaches_the_center_with_its_row(tmp_path: Path) -> None:
    edge_db, center_db = tmp_path / "edge.db", tmp_path / "center.db"
    try:
        edge = await _node(edge_db, EDGE, capture=3)
        await _node(center_db, CENTER, capture=1)
        engine = create_engine(f"sqlite:///{edge_db}")
        with engine.begin() as conn:
            ledger.ensure_peer(conn)
        # Given a Codex call on the edge, started and then seen to end
        call = {"agent_id": "agent-edge", "session_id": THREAD, "tool_call_id": "call_far", "tool_name": "Bash"}
        seen = datetime.now(UTC) - timedelta(seconds=3)
        sync_context.set_process_node(EDGE, "edge")
        try:
            await edge.record_codex_tool_activity(**call, completed=False, input_summary="echo far")
            await edge.record_codex_tool_activity(**call, completed=True, output_summary="far", ended_at=seen)
        finally:
            sync_context.set_process_node("", "standalone")
        # When the edge's batch is taken in by the center
        with engine.connect() as conn:
            batch = upload.read_batch(conn, EDGE, 0)
        engine.dispose()
        ack = await Intake(f"sqlite+aiosqlite:///{center_db}", CENTER).apply(batch, pace=False)
        assert ack.outcome == SyncIntakeOutcome.APPLIED
        # Then the center holds the row with the end it was seen at, and no made-up duration
        query = "SELECT status, ended_at, duration_ms, origin_node FROM agent_activities WHERE session_id = ?"
        on_edge, on_center = _sql(edge_db, query, THREAD), _sql(center_db, query, THREAD)
        assert on_center == on_edge
        status, ended_at, duration_ms, origin = on_center[0]
        assert (status, duration_ms, origin) == ("completed", None, EDGE)
        assert datetime.fromisoformat(ended_at).replace(tzinfo=UTC) == seen
    finally:
        await close_db()
