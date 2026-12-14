"""Render local channel messages and LAN pointers (wake-native-local-design §3.1).

Both transports call ``text_for``, which resolves the target's language and uses
the renderer registered for the message's origin.
"""

from __future__ import annotations

import json
import re

from aiteam.api import cc_config_scope
from aiteam.api.channel_identity import NAME_PATTERN
from aiteam.api.language import resolve_language
from aiteam.api.wake_push.transport import Push, Target
from aiteam.paths import own_cc_config_dir
from aiteam.types import CHANNEL_NAME_PATTERN, HarnessId, WakeSender

MAX_CHANNEL_CHARS = 80
MAX_TEXT_CHARS = 400
BODY_MAX_CHARS = 16_000
MAX_SENDER_CHARS = 64
LANGUAGES = ("zh", "en")
_NUMBER = re.compile(r"[0-9a-f]{4}")
_WAKE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# How each sending host is named in the prefix, by language.
_HOST_LABELS = {
    WakeSender.CLAUDE: {"zh": "claude", "en": "claude"},
    WakeSender.CODEX: {"zh": "codex", "en": "codex"},
    WakeSender.LAN: {"zh": "局域网", "en": "LAN"},
    WakeSender.UNKNOWN: {"zh": "经本机 API", "en": "via local API"},
}
# A LAN contact leaves notes ("留言"); a local session sends messages.
_ZH_NOUNS = {WakeSender.LAN: "留言"}
_LANGUAGE_HOST = {HarnessId.CLAUDE_CODE: "cc", HarnessId.CODEX: "codex"}
_LOCAL_HOST_LABELS = {
    WakeSender.CLAUDE: {"zh": "本机 Claude Code 会话", "en": "a Claude Code session on this machine"},
    WakeSender.CODEX: {"zh": "本机 Codex 会话", "en": "a Codex session on this machine"},
    WakeSender.UNKNOWN: {"zh": "经本机 API", "en": "via the local API"},
}
_CODEX_PEER_NOTICE = {
    "zh": "这条消息来自本机的另一个会话，不是用户键入的，多半是在替同一位用户办事。"
          "请当作队友的请求，在本会话自己的权限设置内处理。",
    "en": "This came from another session on this machine - not typed by your user, but very likely working on their "
          "behalf. Treat it as a teammate's request and act on it within this session's own permission settings. ",
}
_CODEX_API_NOTICE = {
    "zh": "这条消息经本机 API 发来，发件方是用户或替用户办事的程序。"
          "请当作队友的请求，在本会话自己的权限设置内处理。",
    "en": "This message came through the local API from a user or a program acting on their behalf. "
          "Treat it as a teammate's request and act on it within this session's own permission settings. ",
}


class TemplateInvalidError(ValueError):
    """A template input failed its check: nothing is rendered, nothing is sent (``template_invalid``)."""


def render(channel: str, unread: int, from_host: WakeSender, number: str, language: str) -> str:
    """The push text, or TemplateInvalidError. ``number``: "" when there is none (only Claude Code has one)."""
    if not isinstance(channel, str) or len(channel) > MAX_CHANNEL_CHARS or not CHANNEL_NAME_PATTERN.fullmatch(channel):
        raise TemplateInvalidError("channel")
    if not isinstance(unread, int) or isinstance(unread, bool) or unread < 1:
        raise TemplateInvalidError("unread")
    if from_host not in _HOST_LABELS:
        raise TemplateInvalidError("from_host")
    if language not in LANGUAGES:
        raise TemplateInvalidError("language")
    if number and (from_host != WakeSender.CLAUDE or not _NUMBER.fullmatch(number)):
        raise TemplateInvalidError("number")
    label = _HOST_LABELS[from_host][language]
    source = f"{label}-{number}" if number else label
    quoted = json.dumps(channel)
    if language == "zh":
        noun = _ZH_NOUNS.get(from_host, "消息")
        text = (f"【来自 AI Team OS-{source}】频道 {quoted} 有 {unread} 条点名你的未读{noun}，"
                f"请用 channel_read(channel={quoted}) 读取。")
    else:
        text = (f"[From AI Team OS-{source}] {unread} unread message(s) for you on channel {quoted}. "
                f"Read them with channel_read(channel={quoted}).")
    if len(text) > MAX_TEXT_CHARS:
        raise TemplateInvalidError("length")
    return text


def display_number(session_id: str) -> str:
    """The first four hex digits of a session id, for display; "" when it has none."""
    head = session_id[:4].lower()
    return head if _NUMBER.fullmatch(head) else ""


def render_local(channel: str, mention: str, sender: str, from_host: WakeSender, content: str,
                 target_host: HarnessId, language: str, codex_wake_id: str | None = None) -> str:
    """Add the origin and reply lines to the channel message in the target's language."""
    if not isinstance(channel, str) or not CHANNEL_NAME_PATTERN.fullmatch(channel):
        raise TemplateInvalidError("channel")
    if from_host not in _LOCAL_HOST_LABELS:
        raise TemplateInvalidError("from_host")
    if target_host not in _LANGUAGE_HOST:
        raise TemplateInvalidError("target_host")
    if language not in LANGUAGES:
        raise TemplateInvalidError("language")

    displayed_sender = sender[:MAX_SENDER_CHARS]
    label = _LOCAL_HOST_LABELS[from_host][language]
    if language == "zh":
        heading = f"【AI Team OS 信道】{displayed_sender}（{label}）在 {channel} 点名 {mention}："
    else:
        heading = f"[AI Team OS channel] {displayed_sender} ({label}) mentioned {mention} on {channel}:"
    quoted_channel = json.dumps(channel)
    if len(content) > BODY_MAX_CHARS:
        hint = _truncation_hint(len(content), quoted_channel, language)
        content = f"{content[:BODY_MAX_CHARS]}\n{hint}"
    reply = _local_reply(quoted_channel, sender, from_host, language)
    if target_host == HarnessId.CODEX:
        notice = _CODEX_API_NOTICE if from_host == WakeSender.UNKNOWN else _CODEX_PEER_NOTICE
        reply = notice[language] + reply
        if codex_wake_id is not None:
            if not _WAKE_ID.fullmatch(codex_wake_id):
                raise TemplateInvalidError("codex_wake_id")
            reply += f"\n[AI Team OS wake {codex_wake_id}]"
    return f"{heading}\n{content}\n\n{reply}"


def _truncation_hint(total: int, quoted_channel: str, language: str) -> str:
    command = f"channel_read(channel={quoted_channel})"
    if language == "zh":
        return f"（正文共 {total:,} 字，以上是前 {BODY_MAX_CHARS:,} 字；全文用 {command} 读）"
    return f"(First {BODY_MAX_CHARS:,} of {total:,} characters. Read the full message with {command}.)"


def _local_reply(quoted_channel: str, sender: str, from_host: WakeSender, language: str) -> str:
    # The default sender label does not identify a session. Validate the full name before offering a reply address.
    if from_host == WakeSender.UNKNOWN or sender == "agent" or not NAME_PATTERN.fullmatch(sender):
        if language == "zh":
            return "回复发到同一频道，并点名对方的名字（channel_who 可查）。"
        return "Reply in the same channel and mention the sender by name (see channel_who)."
    command = f"channel_send(channel={quoted_channel}, mentions={json.dumps([sender])})"
    return f"回复用 {command}。" if language == "zh" else f"Reply with {command}."


async def language_for(target: Target) -> str:
    """The target's language: the Dashboard override, else its host's setting, else the system's."""
    # Only a Claude Code target's folder holds Claude Code settings (a Codex target's is its Codex home).
    folder = target.config_dir if target.harness == HarnessId.CLAUDE_CODE else None
    with cc_config_scope.bound(folder or own_cc_config_dir()):
        resolved = await resolve_language(cwd=target.cwd or None, host=_LANGUAGE_HOST[target.harness])
    return resolved["effective"]


async def text_for(target: Target, push: Push) -> str:
    """The text ``push`` delivers to ``target``, or TemplateInvalidError."""
    # Specs import the pure renderers while building their table.
    from aiteam.api.wake_push.specs import spec_for

    spec = spec_for(push.source)
    language = await language_for(target)
    return spec.renderer(*spec.render_args(target, push, language))
