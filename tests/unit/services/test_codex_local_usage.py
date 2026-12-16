"""What every reader of Codex's own JSON lines shares: no guessed clock, no silently dropped key."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from aiteam.services.codex_local_usage import parse_usage_time
from aiteam.services.codex_usage_records import decode_line
from aiteam.types import CodexUsageContext

RECORD = ('{"type":"token_usage_record","timestamp":"%s","payload":{"response_id":"r-1",'
          '"usage":{"input_tokens":3,"output_tokens":1}}}')


def decoded(line: str) -> dict:
    return decode_line(line.encode(), CodexUsageContext())[1].observation


def test_a_stated_offset_is_converted_and_a_bare_time_is_not_taken_for_anyones_clock():
    assert decoded(RECORD % "2026-09-14T10:00:00+08:00")["occurred_at"] == datetime(2026, 9, 14, 2, tzinfo=UTC)
    bare = decoded(RECORD % "2026-09-14T10:00:00")
    assert bare["occurred_at"] is None and "invalid_timestamp" in bare["diagnostics"]


@pytest.mark.parametrize("value", [None, 1789000000, "", "yesterday", "2026-09-14", "2026-09-14T10:00:00"])
def test_anything_but_an_iso_time_with_its_offset_is_refused(value):
    with pytest.raises(ValueError):
        parse_usage_time(value)


def test_a_repeated_key_is_refused_instead_of_keeping_its_last_value():
    line = RECORD % "2026-09-14T10:00:00Z"
    assert decoded(line)["diagnostics"] != ["invalid_json"]
    repeated = line.replace('"input_tokens":3', '"input_tokens":3,"input_tokens":9')
    assert decoded(repeated)["diagnostics"] == ["invalid_json"]
