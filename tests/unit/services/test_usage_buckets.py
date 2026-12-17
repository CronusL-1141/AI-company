"""Time buckets from the transcript parser: placement, replacement across reads, and the sums.

The ledger's buckets are produced in the same pass that sums an agent's four layers
(token_attribution.TranscriptUsageCursor). What can go wrong is what these pin:

* a streamed reply's later line (same requestId) replaces its snapshot inside the
  bucket of its first line, also when the two lines arrive in different reads;
* reading in pieces gives exactly the buckets of reading the whole file;
* the buckets add up to the row's four layers and request count, layer by layer;
* a request first seen without a timestamp lands in the bucket of its first line
  that has one.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from aiteam.services.token_attribution import TranscriptUsageCursor, parse_transcript_usage
from aiteam.services.usage_buckets import as_buckets
from aiteam.types import TOKEN_LAYERS, UsageBucket
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, bucket_epoch

T0 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def line(req: str | None, minute: float | None, *, out: int, inp: int = 2, cc: int = 30, cr: int = 400,
         model: str = "claude-test-1", tier: str | None = "standard") -> str:
    usage: dict = {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cc,
                   "cache_read_input_tokens": cr}
    if tier is not None:
        usage["service_tier"] = tier
    row: dict = {"type": "assistant", "message": {"role": "assistant", "model": model, "usage": usage}}
    if req is not None:
        row["requestId"] = req
    if minute is not None:
        row["timestamp"] = (T0 + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")
    return json.dumps(row) + "\n"


def epoch(minute: float) -> int:
    return bucket_epoch((T0 + timedelta(minutes=minute)).timestamp())


def write(path: Path, *lines: str) -> Path:
    path.write_text("".join(lines), encoding="utf-8")
    return path


def append(path: Path, *lines: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(lines))


def buckets(usage: dict) -> dict[tuple[int, str, str], tuple[int, ...]]:
    return {(b.bucket_epoch, b.model, b.service_tier): (*(getattr(b, n) for n in TOKEN_LAYERS), b.requests)
            for b in as_buckets(usage["buckets"])}


def assert_adds_up(usage: dict) -> None:
    """Buckets add up to the totals layer by layer; a request with no timestamp is in none."""
    rows = as_buckets(usage["buckets"])
    assert sum(b.requests for b in rows) + usage["unbucketed_requests"] == usage["api_calls"]
    for name in TOKEN_LAYERS:
        summed = sum(getattr(b, name) for b in rows)
        assert summed == usage[name] if not usage["unbucketed_requests"] else summed <= usage[name], name


class TestBucketClock:
    def test_floors_to_the_quarter_hour_in_utc(self):
        assert bucket_epoch(T0.timestamp() + 899.999) == int(T0.timestamp())
        assert bucket_epoch(T0.timestamp() + 900) == int(T0.timestamp()) + USAGE_BUCKET_SECONDS

    @pytest.mark.parametrize(("raw", "placed"), [
        ("2026-11-20T10:14:59.999Z", True), ("2026-11-20T02:14:59.999-08:00", True),
        (None, False), ("", False), ("yesterday", False), (17, False),
    ])
    def test_transcript_buckets_accept_offsets_and_skip_unreadable_times(self, tmp_path, raw, placed):
        row = json.loads(line("one", None, out=3))
        row["timestamp"] = raw
        usage = parse_transcript_usage(write(tmp_path / "time.jsonl", json.dumps(row) + "\n"))
        assert [bucket[0] for bucket in usage["buckets"]] == ([int(T0.timestamp())] if placed else [])
        assert usage["unbucketed_requests"] == (0 if placed else 1)

    def test_the_shared_type_rejects_an_unaligned_bucket(self):
        with pytest.raises(ValidationError):
            UsageBucket(bucket_epoch=int(T0.timestamp()) + 1, requests=1)
        with pytest.raises(ValidationError):
            as_buckets([(int(T0.timestamp()), "m", "", 1, 1, 1, 1, 0)])  # a bucket holds a request


class TestCursorBuckets:
    def test_requests_land_in_the_bucket_of_their_time(self, tmp_path: Path):
        path = write(tmp_path / "t.jsonl",
                     line("a", 1, out=10), line("b", 14.9, out=20), line("c", 15, out=40, model="claude-test-2"),
                     line("d", 31, out=80, tier=None))
        usage = parse_transcript_usage(path)
        assert buckets(usage) == {
            (epoch(0), "claude-test-1", "standard"): (4, 30, 60, 800, 2),
            (epoch(15), "claude-test-2", "standard"): (2, 40, 30, 400, 1),
            (epoch(30), "claude-test-1", ""): (2, 80, 30, 400, 1),
        }
        assert_adds_up(usage)

    def test_a_streamed_reply_stays_in_its_first_bucket_across_two_reads(self, tmp_path: Path):
        path = write(tmp_path / "t.jsonl", line("a", 14.9, out=3))
        cursor = TranscriptUsageCursor()
        first = cursor.advance(path)
        assert buckets(first) == {(epoch(0), "claude-test-1", "standard"): (2, 3, 30, 400, 1)}
        # The reply's last line arrives in the next read, stamped in the next bucket.
        append(path, line("a", 15.1, out=583), line("b", 16, out=7))
        second = cursor.advance(path)
        assert buckets(second) == {
            (epoch(0), "claude-test-1", "standard"): (2, 583, 30, 400, 1),
            (epoch(15), "claude-test-1", "standard"): (2, 7, 30, 400, 1),
        }
        assert second["api_calls"] == 2
        assert buckets(second) == buckets(parse_transcript_usage(path))
        assert_adds_up(second)

    def test_a_request_first_seen_without_a_time_takes_its_first_timed_line(self, tmp_path: Path):
        path = write(tmp_path / "t.jsonl", line("a", None, out=3))
        cursor = TranscriptUsageCursor()
        early = cursor.advance(path)
        assert early["buckets"] == [] and early["unbucketed_requests"] == 1 and early["output_tokens"] == 3
        assert_adds_up(early)
        append(path, line("a", 20, out=9))
        late = cursor.advance(path)
        assert buckets(late) == {(epoch(15), "claude-test-1", "standard"): (2, 9, 30, 400, 1)}
        assert late["unbucketed_requests"] == 0
        assert_adds_up(late)

    def test_lines_without_a_request_id_are_one_request_each(self, tmp_path: Path):
        path = write(tmp_path / "t.jsonl", line(None, 1, out=5), line(None, 2, out=6))
        usage = parse_transcript_usage(path)
        assert buckets(usage) == {(epoch(0), "claude-test-1", "standard"): (4, 11, 60, 800, 2)}

    @pytest.mark.parametrize("seed", range(4))
    def test_reading_in_pieces_gives_the_buckets_of_the_whole(self, tmp_path: Path, seed: int):
        rng = random.Random(seed)
        lines = []
        for i in range(300):
            req = f"r{rng.randrange(60)}" if rng.random() < 0.9 else None
            minute = None if rng.random() < 0.05 else i * 0.4 + rng.random()
            lines.append(line(req, minute, out=rng.randrange(1, 900), inp=rng.randrange(5),
                              model=rng.choice(["claude-test-1", "claude-test-2"])))
        blob = "".join(lines).encode()
        path = tmp_path / "t.jsonl"
        path.write_bytes(b"")
        cursor = TranscriptUsageCursor()
        cut = 0
        while cut < len(blob):
            nxt = min(len(blob), cut + rng.randrange(1, 4000))  # cuts land mid-line too
            with path.open("ab") as fh:
                fh.write(blob[cut:nxt])
            cut = nxt
            usage = cursor.advance(path)
            if usage is not None:
                assert_adds_up(usage)
        whole = parse_transcript_usage(path)
        assert usage == whole
        assert_adds_up(whole)
