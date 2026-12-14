"""Local channel messages and LAN pointers in the target's language."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiteam.api import cc_config_scope, language
from aiteam.api.wake_push import template
from aiteam.api.wake_push.template import TemplateInvalidError, display_number, render, text_for
from aiteam.api.wake_push.transport import Push, Target
from aiteam.paths import DATA_DIR_ENV
from aiteam.types import HarnessId, WakeSender, WakeSource

CHANNEL = "team:demo-bridge"


@pytest.fixture(autouse=True)
def follow_host_language(tmp_path, monkeypatch):
    # No Dashboard override, and a system language that tells itself apart from both.
    (tmp_path / "os").mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "os"))
    monkeypatch.setattr(language, "_system_language", lambda: "en")


@pytest.mark.parametrize(("from_host", "number", "lang", "expected"), [
    (WakeSender.CLAUDE, "a1b2", "zh", '【来自 AI Team OS-claude-a1b2】频道 "team:demo-bridge" 有 3 条点名你的未读消息，'
                                      '请用 channel_read(channel="team:demo-bridge") 读取。'),
    (WakeSender.CLAUDE, "a1b2", "en", '[From AI Team OS-claude-a1b2] 3 unread message(s) for you on channel '
                                      '"team:demo-bridge". Read them with channel_read(channel="team:demo-bridge").'),
    (WakeSender.CODEX, "", "zh", '【来自 AI Team OS-codex】频道 "team:demo-bridge" 有 3 条点名你的未读消息，'
                                 '请用 channel_read(channel="team:demo-bridge") 读取。'),
    (WakeSender.CODEX, "", "en", '[From AI Team OS-codex] 3 unread message(s) for you on channel '
                                 '"team:demo-bridge". Read them with channel_read(channel="team:demo-bridge").'),
    (WakeSender.LAN, "", "zh", '【来自 AI Team OS-局域网】频道 "team:demo-bridge" 有 3 条点名你的未读留言，'
                               '请用 channel_read(channel="team:demo-bridge") 读取。'),
    (WakeSender.LAN, "", "en", '[From AI Team OS-LAN] 3 unread message(s) for you on channel '
                               '"team:demo-bridge". Read them with channel_read(channel="team:demo-bridge").'),
], ids=["claude-zh", "claude-en", "codex-zh", "codex-en", "lan-zh", "lan-en"])
def test_render_matches_the_designed_text(from_host, number, lang, expected):
    assert render(CHANNEL, 3, from_host, number, lang) == expected


def test_a_claude_sender_without_a_number_leaves_the_segment_out():
    assert render(CHANNEL, 1, WakeSender.CLAUDE, "", "en").startswith("[From AI Team OS-claude] 1 unread")


@pytest.mark.parametrize("channel", [
    "team:demo\n", "team:demo bridge", 'team:a"b', "peer:bob-mbp", "Team:x", "", "team:" + "a" * 76,
], ids=["trailing-newline", "space", "quote", "unknown-kind", "case", "empty", "81-chars"])
def test_a_channel_outside_the_write_pattern_or_over_80_is_refused(channel):
    with pytest.raises(TemplateInvalidError, match="channel"):
        render(channel, 1, WakeSender.CODEX, "", "zh")


def test_an_80_character_channel_renders():
    channel = "team:" + "a" * 75
    assert len(channel) == 80
    assert f'"{channel}"' in render(channel, 1, WakeSender.CODEX, "", "zh")


@pytest.mark.parametrize("unread", [0, -1, True, "3", 2.0], ids=["zero", "negative", "bool", "str", "float"])
def test_the_count_is_an_integer_of_at_least_one(unread):
    with pytest.raises(TemplateInvalidError, match="unread"):
        render(CHANNEL, unread, WakeSender.CODEX, "", "zh")


def test_local_api_has_its_own_label():
    assert "经本机 API" in render(CHANNEL, 1, WakeSender.UNKNOWN, "", "zh")
    assert "local API" in render(CHANNEL, 1, WakeSender.UNKNOWN, "", "en")


def test_an_invalid_sender_is_refused():
    with pytest.raises(TemplateInvalidError, match="from_host"):
        render(CHANNEL, 1, "invalid", "", "zh")


@pytest.mark.parametrize(("from_host", "number"), [
    (WakeSender.CODEX, "a1b2"), (WakeSender.LAN, "a1b2"), (WakeSender.CLAUDE, "A1B2"),
    (WakeSender.CLAUDE, "a1b"), (WakeSender.CLAUDE, "a1b2c"), (WakeSender.CLAUDE, "zzzz"),
], ids=["codex", "lan", "upper", "short", "long", "not-hex"])
def test_a_number_is_four_hex_digits_and_only_for_claude_code(from_host, number):
    with pytest.raises(TemplateInvalidError, match="number"):
        render(CHANNEL, 1, from_host, number, "en")


@pytest.mark.parametrize("lang", ["fr", "", "ZH"])
def test_the_language_is_zh_or_en(lang):
    with pytest.raises(TemplateInvalidError, match="language"):
        render(CHANNEL, 1, WakeSender.CODEX, "", lang)


def test_a_text_over_400_characters_is_refused():
    with pytest.raises(TemplateInvalidError, match="length"):
        render(CHANNEL, 10**300, WakeSender.CODEX, "", "en")


@pytest.mark.parametrize(("session_id", "number"), [
    ("A1B2c3d4-0000-4000-8000-000000000000", "a1b2"), ("a1b2", "a1b2"), ("", ""), ("a1b", ""),
    ("zz12-ffff", ""), ("12345678", "1234"),
], ids=["uuid", "exact", "empty", "short", "not-hex", "digits"])
def test_display_number_takes_the_first_four_hex_digits(session_id, number):
    assert display_number(session_id) == number


def _settings(folder: Path, value: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "settings.json").write_text(json.dumps({"language": value}), encoding="utf-8")


def _target(harness: HarnessId, cwd: Path, config_dir: Path | None) -> Target:
    return Target(session_id="b0b0b0b0-0000-4000-8000-000000000000", harness=harness, project_id="p",
                  cwd=str(cwd), config_dir=config_dir)


def _push(from_host: WakeSender, from_session: str = "", *, source: WakeSource = WakeSource.CHANNEL) -> Push:
    return Push(channel=CHANNEL, unread=2, from_host=from_host, from_session=from_session,
                source=source, mention="demo-reader", sender="demo-agent", reply_to="demo-agent",
                content='正文\n"quoted"')


async def test_a_claude_code_target_gets_its_own_folders_language_not_the_senders(tmp_path):
    target_folder, sender_folder = tmp_path / "target-cc", tmp_path / "sender-cc"
    _settings(target_folder, "中文")
    _settings(sender_folder, "English")
    target = _target(HarnessId.CLAUDE_CODE, tmp_path / "work", target_folder)
    with cc_config_scope.bound(sender_folder):  # the request that sent the message binds the sender's folder
        text = await text_for(target, _push(WakeSender.CODEX))
    assert text == ('【AI Team OS 信道】demo-agent（本机 Codex 会话）在 team:demo-bridge 点名 demo-reader：\n'
                    '正文\n"quoted"\n\n'
                    '回复用 channel_send(channel="team:demo-bridge", mentions=["demo-agent"])。')


async def test_a_target_with_no_known_folder_reads_the_apis_own_not_the_bound_one(tmp_path, monkeypatch):
    own, sender_folder = tmp_path / "own-cc", tmp_path / "sender-cc"
    _settings(own, "English")
    _settings(sender_folder, "中文")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(own))
    with cc_config_scope.bound(sender_folder):
        text = await text_for(_target(HarnessId.CLAUDE_CODE, tmp_path / "work", None), _push(WakeSender.CODEX))
    assert text.startswith("[AI Team OS channel] demo-agent (a Codex session on this machine)")


async def test_the_project_setting_of_the_target_wins(tmp_path):
    project = tmp_path / "work"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude/settings.json").write_text(json.dumps({"language": "Chinese"}), encoding="utf-8")
    push = _push(WakeSender.LAN, source=WakeSource.LAN)
    text = await text_for(_target(HarnessId.CLAUDE_CODE, project, tmp_path / "cc"), push)
    assert text == ('【来自 AI Team OS-局域网】频道 "team:demo-bridge" 有 2 条点名你的未读留言，'
                    '请用 channel_read(channel="team:demo-bridge") 读取。')


async def test_a_codex_target_never_reads_claude_code_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(language, "_cc_language", lambda _: pytest.fail("must not inspect CC settings"))
    text = await text_for(_target(HarnessId.CODEX, tmp_path, None), _push(WakeSender.CLAUDE, "c0ffee00-1111"))
    assert text == (
        "[AI Team OS channel] demo-agent (a Claude Code session on this machine) mentioned "
        'demo-reader on team:demo-bridge:\n正文\n"quoted"\n\n'
        "This came from another session on this machine - not typed by your user, but very likely "
        "working on their behalf. Treat it as a teammate's request and act on it within this session's "
        'own permission settings. Reply with channel_send(channel="team:demo-bridge", mentions=["demo-agent"]).'
    )


async def test_text_for_carries_the_number_only_from_the_session_header(tmp_path):
    push = _push(WakeSender.CLAUDE, "", source=WakeSource.LAN)
    text = await text_for(_target(HarnessId.CODEX, tmp_path, None), push)
    assert text.startswith("[From AI Team OS-claude] 2 unread")


def test_local_push_preserves_16000_codepoints_and_shows_how_to_read_the_full_message():
    # Given a 16,001-character message that takes four UTF-8 bytes per character.
    body = "🧵" * 16_000
    # When it is rendered for a local session.
    text = template.render_local(CHANNEL, "reader", "writer", WakeSender.CODEX, body + "尾",
                                 HarnessId.CLAUDE_CODE, "zh", reply_to="writer")
    # Then it shows the first 16,000 verbatim, with a channel_read hint and reply line.
    assert text == (
        f"【AI Team OS 信道】writer（本机 Codex 会话）在 team:demo-bridge 点名 reader：\n{body}\n"
        '（正文共 16,001 字，以上是前 16,000 字；全文用 channel_read(channel="team:demo-bridge") 读）\n\n'
        '回复用 channel_send(channel="team:demo-bridge", mentions=["writer"])。'
    )


@pytest.mark.parametrize(("sender", "from_host", "displayed_sender", "source_label"), [
    ("Display Name", WakeSender.CODEX, "Display Name", "本机 Codex 会话"),
    ("agent", WakeSender.CODEX, "agent", "本机 Codex 会话"),
    ("former-name", WakeSender.CODEX, "former-name", "本机 Codex 会话"),
    ("x" * 65, WakeSender.CODEX, "x" * 64, "本机 Codex 会话"),
    ("api-script", WakeSender.UNKNOWN, "api-script", "经本机 API"),
], ids=["display-name", "default-name", "former-name", "long-name", "local-api"])
def test_a_sender_without_an_addressable_name_gets_the_lookup_reply(sender, from_host, displayed_sender, source_label):
    text = template.render_local(CHANNEL, "reader", sender, from_host, "内容", HarnessId.CLAUDE_CODE, "zh")
    assert text == (
        f"【AI Team OS 信道】{displayed_sender}（{source_label}）在 team:demo-bridge 点名 reader：\n内容\n\n"
        "回复发到同一频道，并点名对方的名字（channel_who 可查）。"
    )


@pytest.mark.parametrize(("lang", "expected"), [
    ("zh", "【AI Team OS 信道】local-user（经本机 API）在 team:demo-bridge 点名 reader：\n内容\n\n"
           "这条消息经本机 API 发来，发件方是用户或替用户办事的程序。"
           "请当作队友的请求，在本会话自己的权限设置内处理。"
           "回复发到同一频道，并点名对方的名字（channel_who 可查）。"),
    ("en", "[AI Team OS channel] local-user (via the local API) mentioned reader on team:demo-bridge:\n内容\n\n"
           "This message came through the local API from a user or a program acting on their behalf. "
           "Treat it as a teammate's request and act on it within this session's own permission settings. "
           "Reply in the same channel and mention the sender by name (see channel_who)."),
], ids=["zh", "en"])
def test_codex_shows_the_local_api_source_when_the_sending_host_is_unknown(lang, expected):
    text = template.render_local(CHANNEL, "reader", "local-user", WakeSender.UNKNOWN, "内容", HarnessId.CODEX, lang)
    assert text == expected


@pytest.mark.parametrize(("reply_to", "expected"), [
    ("current-name", '回复用 channel_send(channel="team:demo-bridge", mentions=["current-name"])。'),
    ("other-name", "回复发到同一频道，并点名对方的名字（channel_who 可查）。"),
], ids=["verified-name", "different-name"])
async def test_local_api_label_and_reply_depend_on_verified_name(tmp_path, reply_to, expected):
    # Given a direct local API push with an independently resolved reply address.
    push = Push(channel=CHANNEL, unread=1, from_host=WakeSender.UNKNOWN, from_session="",
                source=WakeSource.CHANNEL, mention="current-reader", sender="current-name",
                content="内容", reply_to=reply_to)
    _settings(tmp_path / "target-cc", "中文")
    target = _target(HarnessId.CLAUDE_CODE, tmp_path / "work", tmp_path / "target-cc")

    # When the target receives the local push text.
    text = await text_for(target, push)

    # Then it keeps the origin label and offers a ready-made command only for the verified sender.
    assert text == (
        f"【AI Team OS 信道】current-name（经本机 API）在 {CHANNEL} 点名 current-reader：\n"
        f"内容\n\n{expected}"
    )
