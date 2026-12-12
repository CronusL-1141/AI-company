"""The one text a wake push delivers (design §5.3): who it is from, which channel, how many.

``render`` is a pure function of exactly five inputs: the channel, the unread count,
the sending host, the display number and the language. Nothing anyone wrote reaches
it: no message text, no sender name, no session or task name. The channel is a name
someone chose, so it is held to the write-time pattern, capped at 80 characters and
printed as a JSON string literal both times it appears.

The display number is the first four hex digits of the sending Claude Code session's
id, as its request header said; anyone on the machine can forge that header, so the
number is for a human to read and nothing else. ``display_number`` derives it and is
called once, as an argument of ``render`` in ``text_for``.

``text_for`` is what both transports call: it resolves the target's language (the
existing resolver, for the target's host and working folder, reading a Claude Code
target's own config folder, never the sender's) and renders.
"""

from __future__ import annotations

import json
import re

from aiteam.api import cc_config_scope
from aiteam.api.language import resolve_language
from aiteam.api.wake_push.transport import Push, Target
from aiteam.paths import own_cc_config_dir
from aiteam.types import CHANNEL_NAME_PATTERN, HarnessId, WakeSender

MAX_CHANNEL_CHARS = 80
MAX_TEXT_CHARS = 400
LANGUAGES = ("zh", "en")
_NUMBER = re.compile(r"[0-9a-f]{4}")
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


async def language_for(target: Target) -> str:
    """The target's language: the Dashboard override, else its host's setting, else the system's."""
    # Only a Claude Code target's folder holds Claude Code settings (a Codex target's is its Codex home).
    folder = target.config_dir if target.harness == HarnessId.CLAUDE_CODE else None
    with cc_config_scope.bound(folder or own_cc_config_dir()):
        resolved = await resolve_language(cwd=target.cwd or None, host=_LANGUAGE_HOST[target.harness])
    return resolved["effective"]


async def text_for(target: Target, push: Push) -> str:
    """The text ``push`` delivers to ``target``, or TemplateInvalidError."""
    return render(push.channel, push.unread, push.from_host, display_number(push.from_session),
                  await language_for(target))
