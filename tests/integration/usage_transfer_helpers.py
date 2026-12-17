"""Isolated computers with native usage logs, the real CLI and SQLite readback."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from testlib import home_env
from unit._codex_plan import new_recorder, response, session, write

from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.sync import changelog, context, node
from aiteam.sync.intake import Intake
from aiteam.sync.upload import read_batch
from aiteam.types import HarnessId, NodeIdentity, NodeRole, SyncFace, SyncIntakeOutcome

SOURCE_TREE = Path(__file__).resolve().parents[2] / "src"
QUARTER = datetime(2026, 1, 20, 12, tzinfo=UTC)
MODEL_A, MODEL_B = "gpt-transfer-alpha", "gpt-transfer-beta"
UNPRICED = "gpt-transfer-without-price"
USAGE_TABLES = ("usage_time_buckets", "pricing_usage_buckets")

# Keep the production command and its file writer. Change only the machine and wall clock it sees.
_CLI_ON_OTHER_COMPUTER = """
import runpy
import sys
from datetime import datetime
from aiteam import clock
from aiteam.sync import node

hardware, exported_at = sys.argv[1:3]
del sys.argv[1:3]
node.hardware_uuid = lambda: hardware
if exported_at:
    clock.utc_now = lambda: datetime.fromisoformat(exported_at)
runpy.run_module("aiteam", run_name="__main__")
"""


@dataclass(frozen=True)
class CodexReply:
    thread: str
    tokens: int
    model: str = MODEL_A
    tier: str | None = "default"
    minute: int = 1


@dataclass(frozen=True)
class Machine:
    home: Path

    @property
    def db(self) -> Path:
        return self.home / "usage.sqlite"

    @property
    def url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db}"

    @property
    def catalog(self) -> Path:
        return self.home / "prices.json"

    @classmethod
    async def create(cls, home: Path, *, from_database: Path | None = None, rate: int = 10) -> Machine:
        home.mkdir()
        (home / ".aiteam").mkdir()
        machine = cls(home)
        machine.write_catalog(rate)
        if from_database is None:
            await StorageRepository(db_url=machine.url).init_db()
        else:
            with closing(sqlite3.connect(from_database)) as original, closing(sqlite3.connect(machine.db)) as clone:
                original.backup(clone)
        return machine

    @property
    def engine(self):
        return engine_pool.get_engine(self.url)

    def write_catalog(self, rate: int) -> None:
        stamp = QUARTER.isoformat()
        rates = ((MODEL_A, "standard", rate), (MODEL_B, "standard", 6), (MODEL_B, "fast", 12))
        payload = {
            "schema_version": 1, "currency": "USD", "version": "transfer-test", "verified_at": stamp,
            "aliases": {}, "unpriced_models": [], "records": [
                {
                    "model": model, "tier": tier, "min_input_tokens": 0, "max_input_tokens": None,
                    "source_url": "https://openai.com/api/pricing/", "verified_at": stamp,
                    "effective_from": None, "effective_until": None, "notes": "Test price",
                    "rates": {"input": str(price), "cached_input": "0", "cache_write": "0", "output": "0"},
                }
                for model, tier, price in rates
            ],
        }
        self.catalog.write_text(json.dumps(payload), encoding="utf-8")

    def cli(
        self, *args: str, code: int = 0, hardware: str | None = None, exported_at: datetime | None = None,
    ) -> str:
        stamp = exported_at.isoformat() if exported_at is not None else ""
        launch = (["-m", "aiteam"] if hardware is None else
                  ["-c", _CLI_ON_OTHER_COMPUTER, hardware, stamp])
        result = subprocess.run(
            [sys.executable, *launch, "usage", *args, "--db", str(self.db)],
            env={**os.environ, **home_env(self.home), "AITEAM_DB_PATH": str(self.db),
                 "AITEAM_PRICING_CATALOG": str(self.catalog), "PYTHONPATH": str(SOURCE_TREE),
                 "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1", "COLUMNS": "120"},
            cwd=self.home, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        output = result.stdout + result.stderr
        assert result.returncode == code, output
        return output

    def export(self, path: Path, *, hardware: str | None = None, exported_at: datetime | None = None) -> Path:
        self.cli("export", "--output", str(path), hardware=hardware, exported_at=exported_at)
        assert path.is_file()
        return path

    def import_file(self, path: Path, name: str, *, code: int = 0, hardware: str | None = None) -> str:
        return self.cli("import", str(path), "--name", name, code=code, hardware=hardware)

    def remove(self, name: str) -> str:
        return self.cli("imports", "--remove", name)

    def sql(self, statement: str, *params) -> list[tuple]:
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as reader:
            return reader.execute(statement, params).fetchall()

    def snapshot(self) -> tuple[list[tuple], ...]:
        # Comparing byte strings preserves the exact stored text, including the timestamps.
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as reader:
            reader.text_factory = bytes
            return tuple(reader.execute(f"SELECT * FROM {table} ORDER BY 1,2,3,4").fetchall()
                         for table in USAGE_TABLES)

    async def record_codex(self, *replies: CodexReply) -> None:
        home = self.home / ".codex"
        for reply in replies:
            path = home / "sessions" / f"{reply.thread}.jsonl"
            if not path.exists():
                write(path, session(reply.thread, QUARTER))
            at = QUARTER + timedelta(minutes=reply.minute)
            write(
                path, response(f"response-{reply.thread}-{reply.minute}", at, thread=reply.thread, tokens=reply.tokens,
                         model=reply.model, tier=reply.tier),
            )
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("AITEAM_PRICING_CATALOG", str(self.catalog))
            recorder = new_recorder(self.url, home)
            try:
                stats = await recorder.run_once()
                assert stats.get("bucket_facts_projected") == len(replies), stats
                assert "pricing_error" not in stats, stats
            finally:
                await recorder.stop()

    async def claude_agent(self, session_id: str, member_id: str | None = None) -> str:
        repo = StorageRepository(db_url=self.url)
        if member_id is None:
            agent = await repo.create_agent(
                team_id="team-leader", name="Leader", role="leader", source="hook",
                session_id=session_id, harness=HarnessId.CLAUDE_CODE,
            )
            await repo.update_agent(agent.id, status="busy")
        else:
            team = await repo.create_team(name=f"Team {session_id}", mode="coordinate")
            agent = await repo.create_agent(
                team_id=team.id, name="Member", role="worker", source="hook",
                session_id=session_id, cc_tool_use_id=member_id, harness=HarnessId.CLAUDE_CODE,
            )
        return agent.id

    def claude_transcript(self, session_id: str, tokens: int, member_id: str | None = None) -> Path:
        root = self.home / "transcripts"
        path = (root / f"{session_id}.jsonl" if member_id is None else
                root / session_id / "subagents" / f"agent-{member_id}.jsonl")
        message = {
            "type": "assistant", "requestId": "reply-one", "timestamp": QUARTER.isoformat(),
            "message": {"role": "assistant", "model": "claude-transfer-test", "usage": {
                "input_tokens": tokens, "output_tokens": 1, "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0, "service_tier": "standard",
            }},
        }
        return write(path, json.dumps(message) + "\n")

    async def capture_claude(self, session_id: str, transcript: Path, member_id: str | None = None) -> None:
        repo = StorageRepository(db_url=self.url)
        translator = HookTranslator(repo=repo, event_bus=EventBus(repo=repo))
        event = (
            {"hook_event_name": "Stop", "transcript_path": str(transcript)} if member_id is None else
            {"hook_event_name": "SubagentStop", "agent_transcript_path": str(transcript),
             "agent_id": member_id, "agent_type": "worker"}
        )
        await translator.handle_event({**event, "session_id": session_id, "cwd": str(self.home)})
        assert await translator.drain(timeout=10)

    async def enable_sync(self, node_id: str, role: NodeRole, hardware: str) -> None:
        identity = NodeIdentity(node_id=node_id, role=role, hardware_uuid=hardware)
        node.write_node_identity(node.node_file(self.db), identity)
        async with self.engine.begin() as conn:
            await conn.run_sync(node.register, identity)
            await conn.run_sync(changelog.set_node, node_id, frozenset({SyncFace.SESSION}))

    async def send_usage_to(self, center: Machine, *, origin: str, destination: str) -> None:
        async with self.engine.connect() as conn:
            batch = await conn.run_sync(read_batch, origin, 0)
        assert set(USAGE_TABLES) <= {change.table_name for change in batch.changes}
        original_owner = context.baseline_owner()
        try:
            ack = await Intake(center.url, destination).apply(batch, pace=False)
        finally:
            context.set_baseline_owner(original_owner)
        assert ack.outcome == SyncIntakeOutcome.APPLIED
        assert ack.applied == len(batch.changes)
