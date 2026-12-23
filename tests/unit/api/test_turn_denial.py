"""Whether the model may repeat a tool call Claude Code refused (aiteam.api.turns.denial.try_again)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from aiteam.api.turns import denial
from aiteam.hooks import hook_core

PASSING = "Rate limit reached, try again later"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(hook_core.DATA_DIR_ENV, str(tmp_path))
    return tmp_path


def test_a_passing_refusal_is_repeated_once_however_often_it_comes(data_dir):
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(lambda _: denial.try_again("toolu_1", "WebFetch", {}, PASSING), range(24)))
    assert answers.count(True) == 1
    assert denial.try_again("toolu_2", "WebFetch", {}, PASSING) is True
    # On disk, for the service that starts next and for the sessions that still run the hook process.
    assert set(json.loads((data_dir / denial._RETRIED_FILE).read_text(encoding="utf-8"))) == {"toolu_1", "toolu_2"}


@pytest.mark.parametrize(("call", "tool", "tool_input", "reason"), [
    ("toolu_1", "Bash", {"command": "ls"}, "denied by the user"),
    ("toolu_1", "Read", {"file_path": "/etc/hosts"}, "path is outside the project"),
    ("", "WebFetch", {}, PASSING),
], ids=["refused-for-good", "outside-the-project", "a-call-without-an-id"])
def test_any_other_refusal_stands(data_dir, call, tool, tool_input, reason):
    assert denial.try_again(call, tool, tool_input, reason) is False
    assert not (data_dir / denial._RETRIED_FILE).exists()


def test_an_unreadable_record_starts_over(data_dir):
    (data_dir / denial._RETRIED_FILE).write_text("{broken", encoding="utf-8")
    assert denial.try_again("toolu_1", "WebFetch", {}, PASSING) is True
    assert denial.try_again("toolu_1", "WebFetch", {}, PASSING) is False
