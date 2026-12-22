"""I47 machine check: the preset dictionaries of compressed text are only added to
(scripts/check_compressed_text.py)."""

from __future__ import annotations

import json

import pytest
from testlib import git, script_module

checker = script_module("check_compressed_text")
CODE = checker.code_digests()


def test_the_dictionaries_match_their_record():
    assert checker.main([]) == 0


@pytest.mark.parametrize(("code", "record", "committed", "said"), [
    pytest.param({"1": "other"}, {"1": "a"}, [], "字典 1 的内容变了", id="one byte of a dictionary changed"),
    pytest.param({}, {"1": "a"}, [], "字典 1 从代码里消失了", id="removed"),
    pytest.param({"2": "a"}, {"1": "a"}, [], "字典 1 从代码里消失了", id="renumbered"),
    pytest.param({"1": "a", "2": "b"}, {"1": "a"}, [], "字典 2 还没有记录", id="added without its record"),
    pytest.param({"1": "other"}, {"1": "other"}, [{"1": "a"}], "字典 1 的摘要被改过",
                 id="changed together with its record"),
    pytest.param({}, {}, [{"1": "a", "2": "b"}, {"1": "a"}], "字典 2 的摘要被改过",
                 id="removed together with its record"),
])
def test_what_would_lose_stored_text_fails(code, record, committed, said):
    assert any(said in problem for problem in checker.verdict(code, record, committed))


def test_an_added_dictionary_with_its_record_passes():
    assert checker.verdict({"1": "a", "2": "b"}, {"1": "a", "2": "b"}, [{"1": "a"}]) == []


def test_the_record_is_held_to_every_commit_that_touched_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    record = tmp_path / checker.RECORD
    record.parent.mkdir()
    git(tmp_path, "init", "-q")
    for digests in ({**CODE, "9": "an entry a later commit dropped"}, CODE):
        record.write_text(json.dumps(digests), encoding="utf-8")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-q", "-m", "record")
    assert checker.main([]) == 1
    assert "字典 9 的摘要被改过或删掉了" in capsys.readouterr().out


def test_recording_adds_what_is_missing_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    record = tmp_path / checker.RECORD
    record.parent.mkdir()
    record.write_text("{}", encoding="utf-8")
    assert checker.main(["--record"]) == 0
    assert json.loads(record.read_text(encoding="utf-8")) == CODE
    record.write_text(json.dumps(dict.fromkeys(CODE, "recorded earlier")), encoding="utf-8")
    assert checker.main(["--record"]) == 1  # the code differs from its record: no way to record that away
    assert set(json.loads(record.read_text(encoding="utf-8")).values()) == {"recorded earlier"}
