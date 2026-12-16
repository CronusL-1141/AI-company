"""Bounded, resumable reading of native session logs into usage-journal facts.

Where the logs are and which file is which: ``codex_usage_sources``. What a line
states: ``codex_usage_records``.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import BinaryIO

from aiteam.clock import utc_now
from aiteam.services.codex_usage_records import DecodedLine, decode_line
from aiteam.services.codex_usage_rules import may_still_count
from aiteam.services.codex_usage_sources import open_source, source_id
from aiteam.types import (
    CodexUsageContext,
    CodexUsageObservation,
    CodexUsageScanBatch,
    CodexUsageSourceCursor,
    CodexUsageWindowEvidence,
)

_EMPTY = hashlib.sha256(b"").hexdigest()

# Native rows serialise these leading fields in this order; anything else is unknown.
_ROW_KIND = re.compile(
    rb'\{\s*(?:"timestamp"\s*:\s*"[^"\\]{0,64}"\s*,\s*)?(?:"ordinal"\s*:\s*[0-9]{1,20}\s*,\s*)?'
    rb'"type"\s*:\s*"([a-z_]{1,64})"(?:\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"([A-Za-z_]{1,64})")?',
)
_CONTEXT_KINDS = frozenset({"session_meta", "turn_context", "token_usage_record"})
_CONTEXT_EVENTS = frozenset({"thread_settings_applied", "token_count"})


def _sniff_kind(prefix: bytes) -> str | None:
    """The record kind named by an oversized line's opening bytes, if recognisable."""
    match = _ROW_KIND.match(prefix[:512])
    if match is None:
        return None
    kind, event = match.group(1).decode(), match.group(2)
    return kind if event is None else f"{kind}/{event.decode()}"


def _skip_oversized(kind: str | None, context: CodexUsageContext) -> tuple[CodexUsageContext, DecodedLine]:
    """Skip an unparsed oversized line, keeping the context only when it cannot change it.

    Long sessions write compacted history, tool output and completed items far
    beyond the line budget. Dropping the whole parse context there lost the
    session, provider and model of every later fact in the file.
    """
    root, _, event = (kind or "").partition("/")
    relevant = (
        kind is None or root in _CONTEXT_KINDS
        or (root == "event_msg" and (not event or event in _CONTEXT_EVENTS))
    )
    if relevant:
        return CodexUsageContext(), DecodedLine({"kind": "diagnostic", "diagnostics": ["oversized_line"]})
    return context.model_copy(update={"initial_settings_turn_at": None}), DecodedLine()


def _digest_at(stream: BinaryIO, start: int, length: int) -> str:
    stream.seek(start)
    return hashlib.sha256(stream.read(length)).hexdigest()


def _new_cursor(namespace: str, identity: str, *, revision: int = 0, generation: int = 0) -> CodexUsageSourceCursor:
    """A cursor at the start of a file."""
    return CodexUsageSourceCursor(
        source_id=identity, source_namespace=namespace, revision=revision, generation=generation,
        chain_sha256=_EMPTY, checkpoint_sha256=_EMPTY, prefix_sha256=_EMPTY,
        context=CodexUsageContext(turn_context_seen=False),
    )


def _resumed(stream: BinaryIO, size: int, cursor: CodexUsageSourceCursor) -> tuple[CodexUsageSourceCursor, int]:
    """The cursor to read on from, and the bytes read to check that what it read is still there.

    A file that was cut or rewritten starts over as its next generation.
    """
    read_offset = cursor.offset + cursor.pending_bytes
    checkpoint_length = min(4096, read_offset)
    if size < read_offset or (
        _digest_at(stream, read_offset - checkpoint_length, checkpoint_length) != cursor.checkpoint_sha256
        or _digest_at(stream, 0, cursor.prefix_length) != cursor.prefix_sha256
    ):
        cursor = _new_cursor(cursor.source_namespace, cursor.source_id, revision=cursor.revision,
                             generation=cursor.generation + 1)
    return cursor, checkpoint_length + cursor.prefix_length


def _seal(stream: BinaryIO, cursor: CodexUsageSourceCursor) -> int:
    """Keep digests of the file's start and of the bytes before the cursor; the bytes read for them."""
    read_offset = cursor.offset + cursor.pending_bytes
    tail_length = min(4096, read_offset)
    cursor.checkpoint_sha256 = _digest_at(stream, read_offset - tail_length, tail_length)
    cursor.prefix_length = min(4096, read_offset)
    cursor.prefix_sha256 = _digest_at(stream, 0, cursor.prefix_length)
    return tail_length + cursor.prefix_length


def scan_journal_file(
    path: Path, namespace: str, previous: CodexUsageSourceCursor | None,
    *, max_bytes: int = 2 * 1024 * 1024 + 32768, max_line_bytes: int = 1024 * 1024,
    deadline: float | None = None, max_observations: int = 1000,
) -> CodexUsageScanBatch:
    """Read one bounded file slice; callers run this function in a worker thread."""
    if max_bytes < 16384 or max_line_bytes <= 0 or max_observations <= 0:
        raise ValueError("invalid_journal_budget")
    deadline = time.monotonic() + 1 if deadline is None else deadline
    with open_source(path) as stream:
        before = os.fstat(stream.fileno())
        identity = source_id(namespace, before)
        if previous is not None and (previous.source_id != identity or previous.source_namespace != namespace):
            raise ValueError("journal_source_changed")
        revision = previous.revision if previous is not None else None
        cursor, bytes_read = _resumed(
            stream, before.st_size,
            previous.model_copy(deep=True) if previous is not None else _new_cursor(namespace, identity))
        stream.seek(cursor.offset + cursor.pending_bytes)
        observations: list[CodexUsageObservation] = []
        windows: list[CodexUsageWindowEvidence] = []
        scanned_at = utc_now()
        status = "caught_up"
        while stream.tell() < before.st_size:
            if (
                time.monotonic() >= deadline or bytes_read >= max_bytes - 8192
                or len(observations) >= max_observations
            ):
                status = "scan_limited"
                break
            remaining = min(max_line_bytes + 1, max_bytes - bytes_read - 8192)
            raw = stream.readline(remaining)
            bytes_read += len(raw)
            if not raw:
                break
            complete = raw.endswith(b"\n")
            oversized = cursor.pending_bytes > 0 or len(raw) > max_line_bytes
            if not complete and (len(raw) <= max_line_bytes or remaining < max_line_bytes + 1):
                status = "partial_tail" if stream.tell() >= before.st_size else "scan_limited"
                break
            line_hash = hashlib.sha256(raw).hexdigest()
            if cursor.pending_sha256 is not None:
                line_hash = hashlib.sha256((cursor.pending_sha256 + line_hash).encode()).hexdigest()
            if not complete:
                if not cursor.pending_bytes:
                    cursor.pending_kind = _sniff_kind(raw)
                cursor.pending_bytes += len(raw)
                cursor.pending_sha256 = line_hash
                status = "scan_limited"
                continue
            end = stream.tell()
            if oversized:
                kind = cursor.pending_kind if cursor.pending_bytes else _sniff_kind(raw)
                cursor.context, line = _skip_oversized(kind, cursor.context)
            elif raw.strip():
                cursor.context, line = decode_line(raw, cursor.context)
            else:
                cursor.context = cursor.context.model_copy(update={"initial_settings_turn_at": None})
                line = DecodedLine()
            cursor.chain_sha256 = hashlib.sha256((cursor.chain_sha256 + line_hash).encode()).hexdigest()
            windows += [stated for stated in line.windows
                        if may_still_count(stated.occurred_at, scanned_at, stated.windows)]
            if line.observation is not None:
                observation_id = hashlib.sha256(
                    f"{namespace}:{cursor.chain_sha256}:{cursor.offset}:{end}".encode(),
                ).hexdigest()
                observations.append(CodexUsageObservation(
                    observation_id=observation_id, source_namespace=namespace, source_id=identity,
                    generation=cursor.generation, byte_start=cursor.offset, byte_end=end,
                    line_sha256=line_hash, **line.observation,
                ))
            cursor.offset = end
            cursor.pending_bytes = 0
            cursor.pending_sha256 = None
            cursor.pending_kind = None
            status = "caught_up"
        if os.fstat(stream.fileno()).st_size < before.st_size:
            raise ValueError("journal_source_changed")
        bytes_read += _seal(stream, cursor)
        cursor.revision = (revision or 0) + 1
        cursor.status = status
        cursor.checked_at = utc_now()
        cursor.source_size, cursor.source_mtime_ns = before.st_size, before.st_mtime_ns
        return CodexUsageScanBatch(
            expected_revision=revision, cursor=cursor, observations=observations, windows=windows,
            bytes_read=bytes_read,
        )
