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
# What a Codex pointer (``_codex_pointer``, ``orca_pointer``) opens and ends with.
_POINTER = re.compile(r"(?:【AI Team OS 信道】|\[AI Team OS channel\] ).*\n"
                      rf"\[AI Team OS wake ({_WAKE_ID.pattern})\]", re.DOTALL)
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
# Goes on with the acknowledging call.
_ZH_ALL_PAGES = (
    "若已读条数少于 total，保留起始频道和 wake_id，用累计已读条数作为 wake_offset 续读。读完所有页再确认。\n"
    "每个实际返回的频道只调用一次 "
)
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
    """Render a legacy pointer for the LAN source. Its peer cursor has separate semantics."""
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
                 target_host: HarnessId, language: str, codex_wake_id: str | None = None, project_id: str = "",
                 reply_to: str = "") -> str:
    """Add the origin and reply lines to the channel message in the target's language."""
    if not isinstance(channel, str) or not CHANNEL_NAME_PATTERN.fullmatch(channel):
        raise TemplateInvalidError("channel")
    if from_host not in _LOCAL_HOST_LABELS:
        raise TemplateInvalidError("from_host")
    if target_host not in _LANGUAGE_HOST:
        raise TemplateInvalidError("target_host")
    if language not in LANGUAGES:
        raise TemplateInvalidError("language")

    if target_host == HarnessId.CODEX and codex_wake_id is not None:
        return _codex_pointer(channel, codex_wake_id, mention, project_id, language)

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
        if project_id:
            content += "\n" + _channel_ack(quoted_channel, mention, project_id, language)
    reply = _local_reply(quoted_channel, sender, reply_to, language)
    if target_host == HarnessId.CODEX:
        notice = _CODEX_API_NOTICE if from_host == WakeSender.UNKNOWN else _CODEX_PEER_NOTICE
        reply = notice[language] + reply
    return f"{heading}\n{content}\n\n{reply}"


def _ack_identity(mention: str, project_id: str) -> tuple[str, str]:
    if not isinstance(mention, str) or not NAME_PATTERN.fullmatch(mention):
        raise TemplateInvalidError("mention")
    if not isinstance(project_id, str) or not NAME_PATTERN.fullmatch(project_id):
        raise TemplateInvalidError("project_id")
    return json.dumps(mention), json.dumps(project_id)


def _ack_call(channel_arg: str, reader_arg: str, project_arg: str) -> str:
    return (f"channel_read_ack(channel={channel_arg}, reader={reader_arg}, project_id={project_arg}, "
            "last_read_at=<created_at>)")


def orca_pointer(wake_id: str) -> str:
    """The intake hook supplies the verified starting channel and the project's read instructions."""
    if not isinstance(wake_id, str) or not _WAKE_ID.fullmatch(wake_id):
        raise TemplateInvalidError("codex_wake_id")
    return (f'[AI Team OS channel] channel_read(channel, wake_id="{wake_id}") then '
            f'channel_read_ack(channel, reader_name, created_at, project_id).\n[AI Team OS wake {wake_id}]')


def _codex_pointer(channel: str, wake_id: str, mention: str, project_id: str, language: str) -> str:
    if not isinstance(wake_id, str) or not _WAKE_ID.fullmatch(wake_id):
        raise TemplateInvalidError("codex_wake_id")
    reader_arg, project_arg = _ack_identity(mention, project_id)
    read = f"channel_read(channel={json.dumps(channel)}, wake_id={json.dumps(wake_id)}, limit=200)"
    ack = _ack_call("<channel>", reader_arg, project_arg)
    if language == "zh":
        hint = (
            f"【AI Team OS 信道】有队友点名你。请用 {read} 读取本次唤醒合并的未读消息。"
            f"{_ZH_ALL_PAGES}{ack}。"
            f"{_ack_cursor_rule(language)}按当前会话的权限处理。"
        )
    else:
        hint = (
            f"[AI Team OS channel] Read the grouped unread mentions with {read}. "
            "If fewer than total rows have been read, keep the starting channel and wake_id and set wake_offset "
            "to the number of rows already read. Finish all pages before acknowledging.\n"
            f"Once per channel returned, call {ack}. "
            f"{_ack_cursor_rule(language)} "
            "Handle teammate requests within this session's permissions."
        )
    return f"{hint}\n[AI Team OS wake {wake_id}]"


def wake_id_in(prompt: str) -> str:
    """The wake whose pointer this Codex prompt is; "" for one somebody typed."""
    pointer = _POINTER.fullmatch(prompt)
    return pointer[1] if pointer else ""


def tool_hint(hint: dict) -> str:
    """What a finished tool call tells the model of its session's unread mentions (``observer.tool_hint``)."""
    try:
        reader_arg, project_arg = _ack_identity(hint["reader"], hint["project_id"])
    except TemplateInvalidError:
        return ""  # an argument that cannot be written into the call: the prompt's notice names it
    read = f"channel_read(channel={json.dumps(hint['channel'])}, wake_id={json.dumps(hint['wake_id'])}, limit=200)"
    return (f"AI Team OS 有 {hint['count']} 条新的未读点名。可用 {read} 读取。"
            f"{_ZH_ALL_PAGES}{_ack_call('<channel>', reader_arg, project_arg)}。{_ack_cursor_rule('zh')}")


def queued_pointers(channel: str, wake_id: str, mention: str, project_id: str) -> frozenset[str]:
    """Match the entire input, even if the recipient changed language since it was queued."""
    return frozenset(_codex_pointer(channel, wake_id, mention, project_id, lang) for lang in LANGUAGES)


def _channel_ack(quoted_channel: str, mention: str, project_id: str, language: str) -> str:
    reader_arg, project_arg = _ack_identity(mention, project_id)
    ack = _ack_call(quoted_channel, reader_arg, project_arg)
    if language == "zh":
        return f"读完用 {ack}。{_ack_cursor_rule(language)}"
    return f"After reading, call {ack}. {_ack_cursor_rule(language)}"


def _ack_cursor_rule(language: str) -> str:
    if language == "zh":
        return ("last_read_at 填本频道实际读到的最后一条消息的 created_at。"
                "先补读本项目、本频道收件箱里更早或同一时刻的未读。")
    return ("Use the created_at of the last message actually read in that channel for last_read_at. "
            "Read any earlier or tied unread inbox messages in this project and channel first.")


def _truncation_hint(total: int, quoted_channel: str, language: str) -> str:
    command = f"channel_read(channel={quoted_channel})"
    if language == "zh":
        return f"（正文共 {total:,} 字，以上是前 {BODY_MAX_CHARS:,} 字；全文用 {command} 读）"
    return f"(First {BODY_MAX_CHARS:,} of {total:,} characters. Read the full message with {command}.)"


def _local_reply(quoted_channel: str, sender: str, reply_to: str, language: str) -> str:
    # A well-formed sender label alone does not establish a current name.
    if reply_to != sender or not NAME_PATTERN.fullmatch(reply_to):
        if language == "zh":
            return "回复发到同一频道，并点名对方的名字（channel_who 可查）。"
        return "Reply in the same channel and mention the sender by name (see channel_who)."
    command = f"channel_send(channel={quoted_channel}, mentions={json.dumps([reply_to])})"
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
