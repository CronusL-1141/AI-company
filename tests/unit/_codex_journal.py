"""Synthetic native Codex logs, and recording them through the production journal path."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiteam.services.codex_usage_journal import scan_journal_file
from aiteam.services.codex_usage_sources import source_id, source_namespace
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository


async def record_all(repository: CodexUsageJournalRepository, home: Path, *, max_bytes: int | None = None) -> int:
    """Bring every log under ``home`` up to date, as the recorder does over its ticks.

    Sessions are recorded before archives, each in path order. Returns the
    number of committed scans (a small ``max_bytes`` needs several per file).
    """
    namespace = source_namespace(home)
    options = {} if max_bytes is None else {"max_bytes": max_bytes}
    scans = 0
    for area in ("sessions", "archived_sessions"):
        folder = home / area
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.jsonl")):
            previous = await repository.get_cursor(source_id(namespace, path.stat()))
            while True:
                batch = scan_journal_file(path, namespace, previous, **options)
                assert await repository.commit_batch(batch)
                scans += 1
                previous = batch.cursor
                if batch.cursor.status != "scan_limited":
                    break
    return scans


# ---------------------------------------------------------------- native log rows

START = datetime(2026, 9, 14, 10, tzinfo=UTC)


def row_at(minutes: float) -> str:
    return (START + timedelta(minutes=minutes)).isoformat()


def usage(tokens: int, output: int = 0, cached: int = 0, reasoning: int = 0) -> dict:
    return {
        "input_tokens": tokens, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
        "output_tokens": output, "reasoning_output_tokens": reasoning, "total_tokens": tokens + output,
    }


def meta(session: str = "parent", provider: str | None = "openai", parent: str | None = None,
         minute: float = -20) -> dict:
    return {"timestamp": row_at(minute), "type": "session_meta", "payload": {
        "id": session, "model_provider": provider, "parent_thread_id": parent,
    }}


def modeled_ledger(response: str, minute: float, model: str | None = "gpt-6-astra", *,
                   turn_id: str | None = "turn-one", tokens: int = 100, **token_fields: int) -> dict:
    payload = {"response_id": response, "usage": usage(tokens, **token_fields), "turn_id": turn_id}
    if model is not None:
        payload["model"] = model
    return {"timestamp": row_at(minute), "type": "token_usage_record", "payload": payload}


def log(home: Path, name: str, rows: list[dict], *, archived: bool = False, tail: bytes = b"") -> Path:
    folder = home / ("archived_sessions" if archived else "sessions")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{name}.jsonl"
    target.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows) + tail)
    return target
