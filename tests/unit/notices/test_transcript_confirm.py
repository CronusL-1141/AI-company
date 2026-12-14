"""Confirm or refire deliveries on unreliable channels (docs/user-notice-design.md §5.6)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from aiteam.clock import utc_now
from aiteam.services.notices import ledger, transcript

from .conftest import StubDetector, finding, request, row_ids, write_json


def _transcript(home: Path, records: list[dict], *, name="t.jsonl") -> Path:
    path = home / ".claude" / "projects" / "-proj" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return path


def _shown(content: str, stamp, event="SessionStart", source="resume") -> dict:
    return {"type": "attachment", "timestamp": stamp.isoformat().replace("+00:00", "Z"),
            "attachment": {"type": "hook_system_message", "content": content,
                           "hookName": f"{event}:{source}", "hookEvent": event}}


def _stubs():
    return [
        StubDetector("v", ["api_version_stale"], [finding("api_version_stale", "1:2", old="v1", ver="v2")]),
        StubDetector("r", ["release_available"], [finding(
            "release_available", "cc:1.15.0", ver="v1.15.0", old="v1.14.0", url="u")], timing=("session_start",)),
    ]


async def _resume_then_prompt(repo, path, now):
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="resume"), registry=stubs, now=now)
    assert len(start.delivery_ids) == 2
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    return start, prompt


async def test_displayed_line_is_confirmed_and_not_refired(repo, isolated_home):
    now = utc_now()
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="resume"), registry=stubs, now=now)
    path = _transcript(isolated_home, [_shown(start.user_text, now + timedelta(seconds=1))])
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    assert prompt.user_text == ""
    rows = await repo.list_notice_deliveries(session_id="s1")
    assert all(row.confirmed_at is not None and row.refired_at is None for row in rows)


async def test_missing_line_is_refired_once(repo, isolated_home):
    now = utc_now()
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now)])
    start, prompt = await _resume_then_prompt(repo, path, now)
    assert "v1" in prompt.user_text and "v1.15.0" in prompt.user_text
    assert sorted(row_ids(prompt.delivery_ids)) == sorted(row_ids(start.delivery_ids))
    assert prompt.model_text.startswith("AI Team OS just showed the user")
    again = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=prompt.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=_stubs(), now=now + timedelta(seconds=60),
    )
    assert again.user_text == ""
    rows = await repo.list_notice_deliveries(session_id="s1")
    assert all(row.refired_at is not None for row in rows)
    # The refire went out on a prompt (a reliable exit) and was reported: confirmed.
    assert all(row.confirmed_at is not None for row in rows)


async def test_refired_release_line_starts_the_cool_down(repo, isolated_home):
    """Only confirmed deliveries start the 24h cool-down; a refired one must count."""
    now = utc_now()
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now)])
    _, prompt = await _resume_then_prompt(repo, path, now)
    await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=prompt.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=_stubs(), now=now + timedelta(seconds=60),
    )
    other = await ledger.pending(repo, request(session="s2"), registry=_stubs(), now=now + timedelta(hours=1))
    assert "v1.15.0" not in other.user_text


async def test_old_display_before_the_claim_does_not_count(repo, isolated_home):
    now = utc_now()
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="resume"), registry=stubs, now=now)
    path = _transcript(isolated_home, [_shown(start.user_text, now - timedelta(hours=2))])
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    assert "v1" in prompt.user_text


async def test_unreadable_transcript_refires_only_action_level(repo, isolated_home):
    now = utc_now()
    start, prompt = await _resume_then_prompt(repo, isolated_home / "missing.jsonl", now)
    assert "v1" in prompt.user_text  # api_version_stale is action level
    assert "v1.15.0" not in prompt.user_text  # release_available is status (info)


async def test_paths_outside_the_projects_folder_are_refused(isolated_home, tmp_path):
    outside = tmp_path / "elsewhere.jsonl"
    outside.write_text(json.dumps(_shown("x", utc_now())) + "\n")
    assert await transcript.displayed_messages(str(outside), since=utc_now() - timedelta(hours=1)) is None
    escape = isolated_home / ".claude" / "projects" / ".." / "secret.jsonl"
    escape.parent.mkdir(parents=True, exist_ok=True)
    (isolated_home / ".claude" / "secret.jsonl").write_text("{}\n")
    assert await transcript.displayed_messages(str(escape), since=utc_now()) is None
    stamp = utc_now()
    inside = _transcript(isolated_home, [_shown("[AI Team OS] hi", stamp)])
    shown = await transcript.displayed_messages(str(inside), since=stamp - timedelta(minutes=1))
    assert [(item.hook, item.text) for item in shown] == [("SessionStart:resume", "[AI Team OS] hi")]


async def test_claude_config_dir_moves_the_projects_folder(isolated_home, tmp_path, monkeypatch):
    config = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    path = config / "projects" / "p" / "t.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_shown("[AI Team OS] hi", utc_now())) + "\n")
    assert await transcript.displayed_messages(str(path), since=utc_now() - timedelta(minutes=1))
    default = _transcript(isolated_home, [_shown("[AI Team OS] hi", utc_now())])
    assert await transcript.displayed_messages(str(default), since=utc_now()) is None


async def test_ansi_in_the_recorded_message_is_ignored(isolated_home):
    stamp = utc_now()
    path = _transcript(isolated_home, [_shown("[AI Team OS] \x1b[33mbody\x1b[39m", stamp)])
    messages = await transcript.displayed_messages(str(path), since=stamp)
    assert transcript.shows(messages, "[AI Team OS] body", given_event="SessionStart:resume", given_at=stamp)


async def test_a_record_counts_only_for_the_exit_and_the_giving_it_belongs_to(isolated_home):
    """§17.1: written by the exit the line was given at, and not before that giving, with no slack."""
    given = utc_now().replace(microsecond=123_456)
    stamp = given.replace(microsecond=123_000)  # Claude Code's millisecond stamp of the same millisecond
    path = _transcript(isolated_home, [_shown("[AI Team OS] body", stamp, source="startup")])
    messages = await transcript.displayed_messages(str(path), since=given)
    assert [item.at for item in messages] == [stamp], "read from the giving's millisecond on"

    def shows(at, event="SessionStart:startup"):
        return transcript.shows(messages, "[AI Team OS] body", given_event=event, given_at=at)

    assert shows(given)
    assert not shows(given, "SessionStart:compact"), "another exit wrote it"
    assert not shows(given + timedelta(milliseconds=1)), "a display before this giving"


async def test_only_the_tail_is_read(isolated_home):
    stamp = utc_now()
    filler = [{"type": "user", "pad": "x" * 1000} for _ in range(700)]
    path = _transcript(isolated_home, [_shown("[AI Team OS] early", stamp)] + filler
                       + [_shown("[AI Team OS] late", stamp)])
    messages = await transcript.displayed_messages(str(path), since=stamp - timedelta(minutes=1))
    assert [item.text for item in messages] == ["[AI Team OS] late"]


def _item_lines(response):
    return [line for line in response.user_text.split("\n") if line and " more item" not in line]


async def _prompt_with(repo, path, emitted, registry, now):
    return await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=list(emitted)).model_copy(
            update={"transcript_path": str(path)}),
        registry=registry, now=now,
    )


async def test_lost_lines_are_given_again_even_when_the_prompt_budget_is_spent(repo, isolated_home):
    """Giving a row again takes no budget (design §17.6): both lines the compaction lost come back."""
    now = utc_now()
    prompt_items = StubDetector("p", ["decisions_pending", "api_version_stale"], [
        finding("decisions_pending", "d1", n=1, title="t"),
        finding("api_version_stale", "1:2", old="v1", ver="v2"),
        finding("api_version_stale", "3:4", old="v3", ver="v4"),
    ], timing=("prompt",))
    start_items = StubDetector("s", ["installed_copy_stale", "release_available"], [
        finding("installed_copy_stale", "cc:aaaa", n=3),
        finding("release_available", "cc:1.15.0", ver="v1.15.0", old="v1.14.0", url="u"),
    ], timing=("session_start",))
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now + timedelta(seconds=40))])

    assert (await ledger.pending(repo, request(), registry=[prompt_items], now=now)).user_text == ""
    emitted: list[str] = []
    for index in (1, 2):  # the prompt budget (3) goes to the three prompt items
        response = await _prompt_with(repo, path, emitted, [prompt_items], now + timedelta(seconds=index))
        emitted = response.delivery_ids
    assert len(await repo.list_notice_deliveries(session_id="s1")) == 3
    compact = await ledger.pending(repo, request(source="compact", emitted=emitted), registry=[start_items],
                                   now=now + timedelta(seconds=30))
    assert len(compact.delivery_ids) == 2

    prompt = await _prompt_with(repo, path, compact.delivery_ids, [], now + timedelta(seconds=60))
    assert len(_item_lines(prompt)) == 2
    assert "3 installed hook/skill copies" in prompt.user_text and "v1.15.0" in prompt.user_text
    assert sorted(row_ids(prompt.delivery_ids)) == sorted(row_ids(compact.delivery_ids)), "the same rows, given again"
    rows = {row.key: row for row in await repo.list_notice_deliveries(session_id="s1")}
    assert rows["installed_copy_stale:cc:aaaa"].refired_at is not None
    assert rows["release_available:cc:1.15.0"].refired_at is not None


async def test_a_line_given_again_leaves_the_budget_to_new_lines(repo, isolated_home):
    """One line of budget left: the new line takes it, the lost one comes back beside it for free."""
    now = utc_now()
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now + timedelta(seconds=40))])
    versions = StubDetector("v", ["api_version_stale"], [
        finding("api_version_stale", "1:2", old="v1", ver="v2"),
        finding("api_version_stale", "3:4", old="v3", ver="v4"),
    ], timing=("prompt",))
    first = await _prompt_with(repo, path, [], [versions], now)
    assert len(first.delivery_ids) == 2
    decision = StubDetector("d", ["decisions_pending"], [finding("decisions_pending", "d1", n=1, title="t")],
                            timing=("session_start",))
    compact = await ledger.pending(repo, request(source="compact", emitted=first.delivery_ids),
                                   registry=[decision], now=now + timedelta(seconds=30))
    assert len(compact.delivery_ids) == 1
    versions.findings = [finding("api_version_stale", "5:6", old="v5", ver="v6")]  # outranks a decision
    prompt = await _prompt_with(repo, path, compact.delivery_ids, [versions], now + timedelta(seconds=60))
    lines = _item_lines(prompt)
    assert len(lines) == 2 and "v5" in lines[0] and "waiting for you" in lines[1]
    assert row_ids(compact.delivery_ids)[0] in row_ids(prompt.delivery_ids)
    # The budget is spent now: a further new line waits, while nothing is lost.
    versions.findings.append(finding("api_version_stale", "7:8", old="v7", ver="v8"))
    later = await _prompt_with(repo, path, prompt.delivery_ids, [versions], now + timedelta(seconds=70))
    assert "v7" not in later.user_text


# ---------------------------------------------------------------------------
# /clear: recorded always, painted only by the fullscreen renderer (design §14)
# ---------------------------------------------------------------------------


async def _clear_then_prompt(repo, home: Path, now, *, cwd: str = "", tui_env: str = ""):
    """A /clear start whose lines the transcript records as shown, then the next prompt."""
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="clear").model_copy(update={"cwd": cwd}),
                                 registry=stubs, now=now)
    assert len(start.delivery_ids) == 2
    path = _transcript(home, [_shown(start.user_text, now + timedelta(seconds=1), source="clear")])
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids, tui_env=tui_env).model_copy(
            update={"transcript_path": str(path), "cwd": cwd}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    return prompt, await repo.list_notice_deliveries(session_id="s1")


def _states(rows) -> dict:
    return {row.key.split(":", 1)[0]: (row.confirmed_at is not None, row.refired_at is not None) for row in rows}


async def test_clear_record_on_the_default_renderer_proves_nothing(repo, isolated_home):
    prompt, rows = await _clear_then_prompt(repo, isolated_home, utc_now())
    assert "v1" in prompt.user_text, "the action-level line is shown again"
    assert "v1.15.0" not in prompt.user_text, "a status line is not repeated on a guess"
    # Unknown whether shown: the status line is left written and undelivered (no evidence for
    # the other sessions of its range), the action line waits for its receipt.
    assert _states(rows) == {"api_version_stale": (False, True), "release_available": (False, False)}


async def test_clear_record_counts_on_the_fullscreen_renderer(repo, isolated_home):
    write_json(isolated_home / ".claude" / "settings.json", {"tui": "fullscreen"})
    prompt, rows = await _clear_then_prompt(repo, isolated_home, utc_now())
    assert prompt.user_text == ""
    assert _states(rows) == {"api_version_stale": (True, False), "release_available": (True, False)}


async def test_project_settings_override_the_user_renderer(repo, isolated_home, tmp_path):
    write_json(isolated_home / ".claude" / "settings.json", {"tui": "fullscreen"})
    project = tmp_path / "proj"
    write_json(project / ".claude" / "settings.local.json", {"tui": "default"})
    prompt, _rows = await _clear_then_prompt(repo, isolated_home, utc_now(), cwd=str(project))
    assert "v1" in prompt.user_text


async def test_the_session_environment_overrides_the_setting(repo, isolated_home):
    write_json(isolated_home / ".claude" / "settings.json", {"tui": "fullscreen"})
    forced_off, _ = await _clear_then_prompt(repo, isolated_home, utc_now(), tui_env="default")
    assert "v1" in forced_off.user_text
    assert await transcript.clear_lines_visible("", "fullscreen") is True
    write_json(isolated_home / ".claude" / "settings.json", {"tui": "fullscreen", "axScreenReader": True})
    assert await transcript.clear_lines_visible("", "") is False, "screen-reader mode keeps the classic renderer"
    assert await transcript.clear_lines_visible("", "fullscreen") is False


async def test_a_resume_record_counts_on_any_renderer(repo, isolated_home):
    """Only /clear paints late; on resume the record and the screen go together."""
    now = utc_now()
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="resume"), registry=stubs, now=now)
    path = _transcript(isolated_home, [_shown(start.user_text, now + timedelta(seconds=1))])
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids, tui_env="default").model_copy(
            update={"transcript_path": str(path)}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    assert prompt.user_text == ""


async def test_a_fork_start_is_confirmed_or_refired_like_a_resume(repo, isolated_home):
    now = utc_now()
    stubs = _stubs()
    start = await ledger.pending(repo, request(source="fork"), registry=stubs, now=now)
    rows = await repo.list_notice_deliveries(session_id="s1")
    assert {row.event for row in rows} == {"SessionStart:fork"}
    assert not any(row.channel_reliable for row in rows)
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now, source="fork")])
    prompt = await ledger.pending(
        repo, request(event="UserPromptSubmit", emitted=start.delivery_ids).model_copy(
            update={"transcript_path": str(path)}),
        registry=stubs, now=now + timedelta(seconds=30),
    )
    assert "v1" in prompt.user_text and "v1.15.0" in prompt.user_text
