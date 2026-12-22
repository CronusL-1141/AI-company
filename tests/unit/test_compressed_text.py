"""Text stored compressed (aiteam.compressed_text): what goes in comes out, or is told apart as damaged."""

from __future__ import annotations

import json
import re
from typing import get_args

import pytest

from aiteam import compressed_text
from aiteam.compressed_text import (
    CODEX_USAGE_OBSERVATION,
    DICTIONARIES,
    NO_DICTIONARY,
    UnreadableTextError,
    decode,
    decode_or,
    encode,
)
from aiteam.services.codex_usage_rules import PLAN_PROVIDER
from aiteam.types import CodexServiceTier, CodexUsageObservation, CodexUsageTokens

RECORD = json.dumps({
    "kind": "ledger", "response_id": "resp_0123456789abcdef", "session_id": "s-1", "provider": "openai",
    "usage": {"input_tokens": 120, "cached_input_tokens": 40, "cache_write_input_tokens": 0, "output_tokens": 7,
              "reasoning_output_tokens": 0, "total_tokens": 127},
    "diagnostics": [],
})
# Values as this version writes them. Rows like these stay in databases, so every later
# version reads them: these bytes are never regenerated.
STORED = {
    "with the observation dictionary": (
        "0101990278bbbcbe28e9abc6921ed1921a881b6f6068646c626a666e619998940c8c60ccf457ac6b883b29e18c5d4323039c"
        "116c62407a149be38d6303cc48363432c752edc4d60200d0e25c86", RECORD),
    "without a dictionary": (
        "01008c01789c7bb17ef7d3b6990a2f06030500ca545939", "读写 " * 20),
}
TEXTS = {
    "a record": RECORD,
    "Chinese and emoji": "把第一版的读侧先发出去 \U0001f680 " * 30,
    "line breaks and tabs": "a\r\n\tb\n\n" * 50,
    "escapes and a NUL": 'path\\to\\"x"\x00\\ud800' * 40,
    "longer than one length byte": "abcdefghij" * 20_000,
}


@pytest.mark.parametrize("dictionary", [NO_DICTIONARY, *DICTIONARIES])
@pytest.mark.parametrize("name", TEXTS)
def test_a_text_comes_back_byte_for_byte_and_takes_less_room(name, dictionary):
    text = TEXTS[name]
    stored = encode(text, dictionary)
    assert isinstance(stored, bytes) and len(stored) < len(text.encode())
    assert decode(stored) == text


@pytest.mark.parametrize("text", ["", "ls", "git status", "7f3c9a1e"])
def test_a_text_that_does_not_get_smaller_is_stored_as_it_is(text):
    assert encode(text) == text and decode(encode(text)) == text


def test_every_value_stored_as_text_is_read_as_it_is():
    for value in ("", RECORD, "\x01 starts like a format byte", None):
        assert decode(value) is value


@pytest.mark.parametrize("name", STORED)
def test_values_written_by_this_version_stay_readable(name):
    stored, text = STORED[name]
    assert decode(bytes.fromhex(stored)) == text


def test_a_value_cut_short_anywhere_is_unreadable():
    stored = encode(RECORD, CODEX_USAGE_OBSERVATION)
    for length in range(len(stored)):
        with pytest.raises(UnreadableTextError):
            decode(stored[:length])


def test_a_value_with_a_changed_byte_never_reads_as_another_text():
    stored = encode(RECORD, CODEX_USAGE_OBSERVATION)
    unreadable = 0
    for position in range(len(stored)):
        for flip in (0x01, 0x80, 0xFF):
            damaged = bytearray(stored)
            damaged[position] ^= flip
            try:
                assert decode(bytes(damaged)) == RECORD, position  # a bit the stream does not use
            except UnreadableTextError:
                unreadable += 1
    assert unreadable > 2.9 * len(stored)


@pytest.mark.parametrize("stored", [
    pytest.param(b"\x02" + encode(RECORD)[1:], id="a format of a later version"),
    pytest.param(b"\x01\x63" + encode(RECORD)[2:], id="a dictionary of a later version"),
    pytest.param(encode(RECORD) + b"\x00", id="bytes after the end"),
    pytest.param(b"\x01" + b"\xff" * 12, id="a number without an end"),
    pytest.param(RECORD.encode(), id="the bytes of a text"),
])
def test_what_is_not_a_value_of_this_format_is_unreadable(stored):
    with pytest.raises(UnreadableTextError):
        decode(stored)


def test_a_value_that_would_grow_past_its_stated_length_is_stopped_there():
    grown = encode("0" * 5_000_000)
    start = compressed_text._read_varint(grown, 2)[1]
    claimed = bytes((1, 0)) + compressed_text._varint(10) + grown[start:]
    with pytest.raises(UnreadableTextError, match="another length"):
        decode(claimed)


def test_an_unreadable_value_is_logged_once_and_stands_in(caplog):
    damaged = encode(TEXTS["Chinese and emoji"])[:-3]
    assert [decode_or(damaged, "-") for _ in range(3)] == ["-"] * 3
    assert len([record for record in caplog.records if "cannot be read back" in record.message]) == 1
    assert decode_or(RECORD, "-") == RECORD


def _literals(annotation: object) -> set[str]:
    """Every string a type spells out, however deep."""
    if isinstance(annotation, str):
        return {annotation}
    return {value for option in get_args(annotation) for value in _literals(option)}


def test_the_dictionary_names_only_what_the_code_defines():
    """It ships with the product: field names and fixed values, nothing taken from a record."""
    fields = CodexUsageObservation.model_fields
    allowed = {*fields, *CodexUsageTokens.model_fields, *_literals(CodexServiceTier),
               *(value for field in fields.values() for value in _literals(field.annotation)),
               # Fixed by Codex or by a time's spelling: the plan's provider, how a session was started, UTC.
               PLAN_PROVIDER, "cli", "exec", "Z", ""}
    text = DICTIONARIES[CODEX_USAGE_OBSERVATION].decode("ascii")
    assert set(re.findall(r'"([^"]*)"', text)) <= allowed
    assert set(re.sub(r'"[^"]*"', "", text)) <= set("{}[]:, 0") | set("nulltruefalse")
