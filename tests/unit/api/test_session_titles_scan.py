"""The bounded transcript read behind Claude Code session titles (aiteam.api.session_titles)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aiteam.api import session_titles
from aiteam.api.session_titles import TitleSource, read_titles

SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def _title(text: str) -> str:
    return _line({"type": "ai-title", "aiTitle": text, "sessionId": SESSION})


def _filler(size: int) -> str:
    return _line({"type": "user", "message": {"content": "x" * size}})


def _title_of(path: Path) -> str | None:
    return read_titles([TitleSource(SESSION, "claude-code", str(path))]).get(SESSION)


def test_a_title_line_still_being_written_is_not_read_until_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text(_title("Done") + _title("Being writ")[:-1], encoding="utf-8")
    assert _title_of(path) == "Done"

    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n" + _title("Next"))
    assert _title_of(path) == "Next"


def test_only_the_tail_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_titles, "SCAN_LIMIT", 4096)
    path = tmp_path / "t.jsonl"
    path.write_text(_title("Too far back") + _filler(8000), encoding="utf-8")
    assert _title_of(path) is None

    # The limit cuts through the long line; the whole lines after the cut are read.
    near = tmp_path / "near.jsonl"
    near.write_text(_filler(8000) + _title("Near the end"), encoding="utf-8")
    assert _title_of(near) == "Near the end"


def test_a_grown_file_is_read_on_from_where_it_was_read_to(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text(_filler(10) + _title("Kept AAAA"), encoding="utf-8")
    assert _title_of(path) == "Kept AAAA"

    # The bytes already read are not read again: an edit there is not seen, an append is.
    text = path.read_text(encoding="utf-8").replace("Kept AAAA", "Edit BBBB")
    path.write_text(text + _filler(10), encoding="utf-8")
    assert _title_of(path) == "Kept AAAA"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(_title("Appended"))
    assert _title_of(path) == "Appended"


def test_a_file_that_grew_past_the_limit_keeps_its_last_title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_titles, "SCAN_LIMIT", 4096)
    path = tmp_path / "t.jsonl"
    path.write_text(_title("Before the burst"), encoding="utf-8")
    assert _title_of(path) == "Before the burst"

    with path.open("a", encoding="utf-8") as stream:
        stream.write(_filler(10_000))
    assert _title_of(path) == "Before the burst"


def test_title_text_quoted_inside_a_message_is_not_a_title(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    quoted = '{"type":"ai-title","aiTitle":"Not mine"}'
    path.write_text(_title("Mine") + _line({"type": "user", "message": {"content": quoted}}), encoding="utf-8")

    assert _title_of(path) == "Mine"


def test_an_overlong_line_is_content_not_a_title(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text(_title("Short") + _line({"type": "ai-title", "aiTitle": "y" * 70_000}), encoding="utf-8")

    assert _title_of(path) == "Short"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
def test_a_pipe_in_place_of_the_transcript_does_not_hold_the_reader(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    os.mkfifo(path)

    assert _title_of(path) is None


class _OsWithout:
    """The os module as a platform without some of its names has it (Windows: no O_NONBLOCK, no pread)."""

    def __init__(self, *missing: str) -> None:
        self._missing = frozenset(missing)

    def __getattr__(self, name: str):
        if name in self._missing:
            raise AttributeError(f"module 'os' has no attribute {name!r}")
        return getattr(os, name)


def test_a_platform_without_non_blocking_opens_or_positioned_reads_reads_titles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_titles, "os", _OsWithout("O_NONBLOCK", "pread"))
    path = tmp_path / "t.jsonl"
    path.write_text(_filler(10) + _title("First"), encoding="utf-8")
    assert _title_of(path) == "First"

    # A grown file is read on from where it was read to, from the middle of the file.
    with path.open("a", encoding="utf-8") as stream:
        stream.write(_filler(10) + _title("Appended"))
    assert _title_of(path) == "Appended"


def test_a_recorded_path_the_system_cannot_name_has_no_title() -> None:
    assert _title_of(Path("held\x00name.jsonl")) is None
