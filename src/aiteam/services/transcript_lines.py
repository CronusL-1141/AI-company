"""Reads a session's transcript on from a position in the file, one whole line at a time.

What the readers of the hosts share (transcript_tool_calls and codex_rollout_calls beside
this): both hosts append a JSON object a line and never rewrite one, and differ in what the
lines say.

A position is how far whole lines were read, with a digest of the bytes before it: a file
that is no longer the one read (cut, replaced) does not match and is read again from its
start, which adds nothing twice (aiteam.storage.transcript_tool_calls).

Reading a long file is seconds of pure Python: ``answer`` does one read in a process of its
own (aiteam.one_shot_child), so what is imported here is what such a process waits for.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any, BinaryIO

from aiteam.clock import parse_utc
from aiteam.services.tool_call_text import TOOL_USE_ID_RE
from aiteam.transcript_calls import (  # not from aiteam.types, which a child process would wait for
    TranscriptBatch,
    TranscriptPosition,
)

# The entry of a line that starts or ends calls of this transcript's own, None for any other line.
EntryOf = Callable[[bytes], dict[str, Any] | None]
# Takes into a batch the calls such an entry, of this time and at this place in the file, starts or
# ends; the last argument is where the calls without a result yet start.
Take = Callable[[dict[str, Any], str, int, TranscriptBatch, dict[str, int]], None]

_ANCHOR_BYTES = 256


def resume(file: BinaryIO, position: TranscriptPosition) -> TranscriptPosition:
    """Where to read on from, and ``file`` stands: at ``position``, or at the start of a file that
    no longer holds what was read up to there."""
    if position.offset and _position_at(file, position.offset).anchor != position.anchor:
        position = TranscriptPosition()
    file.seek(position.offset)
    return position


def read_on(
    file: BinaryIO, batch: TranscriptBatch, entry_of: EntryOf, take: Take, *, since: datetime, limit: int,
) -> None:
    """Take in the lines from where ``file`` stands, about ``limit`` calls at most, and move the batch's position.

    Lines written before ``since`` are passed over. The last line counts once its newline
    is there: until then it may still be being written.
    """
    still_open = dict(batch.position.open)
    end = _collect(file, batch, entry_of, take, still_open, since, limit)
    batch.position = replace(_position_at(file, end), open=still_open)


def usable(call_id: object) -> bool:
    """Whether a host's call id can stand for the call."""
    return isinstance(call_id, str) and TOOL_USE_ID_RE.fullmatch(call_id) is not None


def answer(read: Callable[..., TranscriptBatch]) -> None:
    """A child process' whole work: one ``read``, asked for on stdin and answered on stdout."""
    request = json.load(sys.stdin)
    batch = read(request["path"], request["id"], TranscriptPosition(**request["position"]),
                 since=parse_utc(request["since"]), limit=request["limit"])
    json.dump(asdict(batch), sys.stdout)


def _collect(
    file: BinaryIO, batch: TranscriptBatch, entry_of: EntryOf, take: Take, still_open: dict[str, int],
    since: datetime, limit: int,
) -> int:
    """Take in whole lines until the limit or the last of them; where it ends."""
    while len(batch.starts) + len(batch.ends) < limit:
        start = file.tell()
        line = file.readline()
        if not line.endswith(b"\n"):
            return start
        if (entry := entry_of(line)) is None:
            continue
        at = parse_utc(entry.get("timestamp"))
        if at is not None and at >= since:
            take(entry, at.isoformat(), start, batch, still_open)
    batch.more = True
    return file.tell()


def _position_at(file: BinaryIO, offset: int) -> TranscriptPosition:
    start = max(0, offset - _ANCHOR_BYTES)
    file.seek(start)
    before = file.read(offset - start)
    if len(before) < offset - start or not offset:
        return TranscriptPosition()
    return TranscriptPosition(offset, hashlib.blake2b(before, digest_size=16).hexdigest())
