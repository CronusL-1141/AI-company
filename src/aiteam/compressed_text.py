"""Text stored compressed in a database column: its stored form, written and read back.

A value of such a column (aiteam.storage.compressed_columns) is stored in one of two
forms, side by side in one table: as text, like every row up to now, or as a BLOB that
holds the text compressed. SQLite keeps the storage class of every value (``typeof``),
so a reader never guesses the form from the content. The BLOB:

    format (1 byte, 0x01) | dictionary id | length of the text in bytes | zlib stream

with both numbers as varints (7 bits a byte, lowest first). The zlib stream ends with a
checksum of the text and names the dictionary it was made with, so a damaged value is
told from a good one and never read as other text.

This version reads both forms and writes only text. ``encode`` is for the tests and for
the next version, which connects it on the bind side of the types in
``aiteam.storage.compressed_columns``: every row a node writes about its own sessions
passes there. That version raises the database to schema generation 2, which this one
opens and older ones refuse (``aiteam.storage.schema_generation``): they fail on BLOBs.

Standard library only, and no import of the storage package: the read-only health scan
(aiteam.json_integrity) uses it without that package's import-time side effects.
"""

from __future__ import annotations

import logging
import zlib
from functools import cache, lru_cache
from typing import Any

logger = logging.getLogger(__name__)

_FORMAT = 0x01
_LEVEL = 6
# Enough for a length of 32 GiB. A longer run of continuation bytes is damage.
_VARINT_BYTES = 5

NO_DICTIONARY = 0
CODEX_USAGE_OBSERVATION = 1

# What the JSON of codex_usage_observations.payload repeats in every row: its keys with
# the punctuation between them, and the fixed values the code itself writes. No value of
# a real record is in here. Runs a record is likely to hold come late and long: zlib
# spells a near match shorter, and one long match shorter than two.
_TOKEN_COUNTS = (
    '{"input_tokens": , "cached_input_tokens": , "cache_write_input_tokens": 0, "output_tokens": , '
    '"reasoning_output_tokens": , "total_tokens": }'
)
_CODEX_USAGE_OBSERVATION_TEXT = (
    '"invalid_json", "invalid_schema", "invalid_timestamp", "invalid_tokens", "oversized_line", '
    '"missing_provider", "missing_response_id"], "service_tier_source": "session_meta", '
    '"service_tier_source": "payload", "service_tier_source": "matching_turn_context", '
    '"model_source": "matching_turn_context", "service_tier": "priority", "service_tier": "fast", '
    '"service_tier": "flex", '
    # An older Codex's token count.
    '"kind": "legacy", "occurred_at": "Z", "saved_at": "Z", "response_id": null, "session_id": "", '
    '"thread_id": null, "parent_thread_id": "", "turn_id": null, "provider": "openai", "model": null, '
    '"model_source": null, "service_tier": null, "service_tier_source": null, "usage": null, '
    '"total_token_usage": ' + _TOKEN_COUNTS + ', "last_token_usage": ' + _TOKEN_COUNTS +
    ', "diagnostics": ["missing_model", "missing_service_tier"], "provider_evidence_at": "Z", '
    '"session_child": false, "session_source": "cli", "session_started_at": "Z", "first_turn_id": "", '
    '"service_tier_present": null}'
    # What a thread the user started has in place of a child thread's values.
    '"parent_thread_id": null, "turn_id": "", "service_tier": null, "service_tier_source": null, '
    '"usage": {"input_tokens": , "diagnostics": ["missing_service_tier"], "provider_evidence_at": "Z", '
    '"session_child": false, "session_source": "exec", "session_started_at": "Z", "session_child": false, '
    '"session_source": "cli", "session_started_at": "Z", "first_turn_id": "", "service_tier_present": false}'
    # A whole response record.
    '{"observation_id": "", "source_namespace": "", "source_id": "", "generation": 0, "byte_start": , '
    '"byte_end": , "line_sha256": "", "kind": "ledger", "occurred_at": "Z", "saved_at": "Z", '
    '"response_id": "", "session_id": "", "thread_id": "", "parent_thread_id": "", "turn_id": "", '
    '"provider": "openai", "model": "", "model_source": "payload", "service_tier": "default", '
    '"service_tier_source": "thread_settings", "usage": ' + _TOKEN_COUNTS +
    ', "total_token_usage": null, "last_token_usage": null, "diagnostics": [], "provider_evidence_at": "Z", '
    '"session_child": true, "session_source": null, "session_started_at": "Z", "first_turn_id": "", '
    '"service_tier_present": true}'
)

# The preset dictionaries by the id stored with every value made with one. Append only,
# forever: a value can be read back only with the very bytes it was made with, so an
# entry is never changed, renumbered or removed, also when the keys above have moved on.
# A better dictionary is a new entry, and writing with it a new schema generation.
# scripts/check_compressed_text.py (I47) holds every id to the digest recorded when it
# was added.
DICTIONARIES: dict[int, bytes] = {
    CODEX_USAGE_OBSERVATION: _CODEX_USAGE_OBSERVATION_TEXT.encode("ascii"),
}


class UnreadableTextError(ValueError):
    """A stored BLOB that does not give its text back: damaged, or made by a later version."""


def encode(text: str, dictionary: int = NO_DICTIONARY) -> str | bytes:
    """The stored form of ``text``: compressed, or ``text`` itself where that is no larger.

    Only the tests call it in this version (see the module docstring).
    """
    raw = text.encode("utf-8")
    deflater = _deflater(dictionary).copy()
    stored = b"".join((
        bytes((_FORMAT,)), _varint(dictionary), _varint(len(raw)), deflater.compress(raw), deflater.flush(),
    ))
    return stored if len(stored) < len(raw) else text


def decode(stored: Any) -> Any:
    """The text of a stored value; a value that is not a BLOB is returned as it is.

    Raises UnreadableTextError for a BLOB that does not hold a text of this format.
    """
    if not isinstance(stored, bytes):
        return stored
    if not stored or stored[0] != _FORMAT:
        raise UnreadableTextError("unknown format")
    dictionary, start = _read_varint(stored, 1)
    length, start = _read_varint(stored, start)
    try:
        inflater = _inflater(dictionary)
        # One byte of room beyond the length: a stream that holds more is told apart, and
        # none can take more memory than its value says it needs.
        raw = inflater.decompress(memoryview(stored)[start:], length + 1)
        if not inflater.eof or inflater.unused_data or len(raw) != length:
            raise UnreadableTextError("incomplete or of another length")
        return raw.decode("utf-8")
    except (zlib.error, UnicodeDecodeError) as exc:
        raise UnreadableTextError(str(exc)) from exc


def decode_or(stored: Any, stand_in: str) -> Any:
    """``decode``, with ``stand_in`` for a value that does not give its text back (which is logged)."""
    try:
        return decode(stored)
    except UnreadableTextError as exc:
        _warn(str(exc), zlib.crc32(stored))
        return stand_in


@lru_cache(maxsize=1024)
def _warn(problem: str, checksum: int) -> None:
    """Once per value: a page that polls would otherwise fill the log with one damaged row."""
    logger.warning("A stored compressed text cannot be read back (%s; crc32 %08x)", problem, checksum)


@cache
def _deflater(dictionary: int) -> Any:
    """A compressor that has taken the dictionary in, to be copied for each value: hashing
    it again every time would double the cost of a value."""
    if dictionary == NO_DICTIONARY:
        return zlib.compressobj(_LEVEL)
    return zlib.compressobj(_LEVEL, zdict=DICTIONARIES[dictionary])


def _inflater(dictionary: int) -> Any:
    if dictionary == NO_DICTIONARY:
        return zlib.decompressobj()
    if dictionary not in DICTIONARIES:
        raise UnreadableTextError(f"unknown dictionary {dictionary}")
    return zlib.decompressobj(zdict=DICTIONARIES[dictionary])


def _varint(number: int) -> bytes:
    groups = bytearray()
    while number > 0x7F:
        groups.append(number & 0x7F | 0x80)
        number >>= 7
    groups.append(number)
    return bytes(groups)


def _read_varint(stored: bytes, start: int) -> tuple[int, int]:
    """The number at ``start``, and where the bytes after it begin."""
    number = 0
    for index, byte in enumerate(stored[start:start + _VARINT_BYTES]):
        number |= (byte & 0x7F) << (7 * index)
        if byte < 0x80:
            return number, start + index + 1
    raise UnreadableTextError("incomplete header")
