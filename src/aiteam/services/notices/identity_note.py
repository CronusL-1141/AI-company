"""The model note that tells a session its channel names and how its declarations came out.

Said at a prompt, appended to the model text of ``POST /api/notices/pending``. It is
not a catalog entry: it has no user line, takes none of a context's line budget
(docs/user-notice-design.md §17.6), and never pushes a notice the user should see
into "model only". Two parts, each when due:

* the session's names, once per context generation (again after a compaction or
  /clear), not offered unasked to a Claude Code SDK run (``sdk-cli``);
* every outcome of its channel_identity calls not told yet, oldest first, all of
  a turn's calls together; a former holder hears that its name passed on.

Told at most once: whether a part was said is recorded with the row it came from
(aiteam.storage.channel_identities), so an API restart does not repeat it, and a
hook that fails to write the note loses it. The names said and the outcomes told
come from the one transaction that marks them told. The rest of the prompt's notes
are ready by now and must not wait on the database for this one: with nothing due
no lock is taken, and a lock that cannot be had at once leaves the note to the next
prompt. Only names and well-formed tokens are shown; nothing here repeats a
session's raw input.
"""

from __future__ import annotations

import logging

from sqlalchemy.exc import OperationalError

from aiteam.api.channel_identity import PROBLEM_TEXT, shown
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import ChannelDeclaration, ChannelDeclarationState, ChannelSessionIdentity, task_mention

logger = logging.getLogger(__name__)

# Outcomes listed in one note; older ones are counted, not repeated.
MAX_OUTCOMES = 5
# Longest wait for the write lock: the prompt's fetch has 1.2s in all.
LOCK_WAIT_S = 0.2
_SDK_ENTRYPOINT = "sdk-cli"
_NONE = {"zh": "无", "en": "none"}
_TEXT = {
    "zh": {
        "names": "你在 OS 信道上的名字：基础名 {base}；声明名 {declared}；任务 {task}。",
        "usage": "点名其中任何一个都能找到你。用 channel_identity 声明或清除名字与任务（空串清除），"
                 "channel_who 列出本项目各会话的名字。",
        "outcomes": "声明结果：",
        "older": "另有 {n} 条更早的结果略去。",
        "applied": "声明已生效（{what}）。",
        "applied_nothing": "这次调用没有改动名字或任务。",
        "rejected": "{what} 没有生效：{why}。",
        "superseded": "{what} 没有生效：另一次更新的声明已经改过它。",
        "released": "你的声明名 {name} 在你离场期间转给了 {holder}。",
        "call": "这次声明", "name": "名字 {value}", "clear_name": "清除名字",
        "task": "任务 {value}", "clear_task": "清除任务",
    },
    "en": {
        "names": "Your names on the OS channels: base name {base}; declared name {declared}; task {task}.",
        "usage": "A mention of any of them reaches you. Declare or clear a name or task with channel_identity "
                 "(an empty string clears); channel_who lists the names of this project's sessions.",
        "outcomes": "Declaration outcomes:",
        "older": "{n} older outcome(s) left out.",
        "applied": "Declaration took effect ({what}).",
        "applied_nothing": "This call changed neither the name nor the task.",
        "rejected": "{what} did not take effect: {why}.",
        "superseded": "{what} did not take effect: a newer declaration had already changed it.",
        "released": "Your declared name {name} passed to {holder} while you were away.",
        "call": "This declaration", "name": "name {value}", "clear_name": "clearing the name",
        "task": "task {value}", "clear_task": "clearing the task",
    },
}


async def identity_note(repo, *, session_id: str, context_gen: str, entrypoint: str, language: str) -> str:
    """The note due for this session at this prompt, or "" (and what it says is marked told)."""
    store = ChannelIdentityStore(repo.db_url)
    names_wanted = entrypoint != _SDK_ENTRYPOINT
    if not await store.note_due(session_id, context_gen, names_wanted=names_wanted):
        return ""
    try:
        note = await store.claim_note(session_id, context_gen, names_wanted=names_wanted, now=utc_now(),
                                      wait_s=LOCK_WAIT_S)
    except OperationalError as error:
        if "locked" not in str(error):
            raise
        logger.info("identity note of session %s left to the next prompt: database busy", session_id[:8])
        return ""
    if note is None or not (note.outcomes or note.names_due):
        return ""
    lang = language if language in _TEXT else "en"
    text, outcomes = _TEXT[lang], note.outcomes
    parts = [_names(note.identity, lang)] + ([text["usage"]] if note.names_due else [])
    if outcomes:
        parts.append(text["outcomes"])
        if len(outcomes) > MAX_OUTCOMES:
            parts.append(text["older"].format(n=len(outcomes) - MAX_OUTCOMES))
        parts += [f"- {_outcome(call, lang)}" for call in outcomes[-MAX_OUTCOMES:]]
    return "\n".join(parts)


def _names(identity: ChannelSessionIdentity, lang: str) -> str:
    return _TEXT[lang]["names"].format(
        base=identity.base_name, declared=identity.declared_name or _NONE[lang],
        task=identity.task_mention or _NONE[lang],
    )


def _what(call: ChannelDeclaration, lang: str, fields: tuple[str, ...]) -> str:
    """The parts of a call meant by ``fields``, as the model can read them back."""
    text, parts = _TEXT[lang], []
    if "name" in fields and call.want_name is not None:
        parts.append(text["name"].format(value=shown(call.want_name, lang)) if call.want_name
                     else text["clear_name"])
    if "task" in fields and call.want_task is not None:
        task = task_mention(call.want_task.removeprefix("task-")) if _token(call.want_task) else shown(None, lang)
        parts.append(text["task"].format(value=task) if call.want_task else text["clear_task"])
    return "、".join(parts) if lang == "zh" else ", ".join(parts)


def _token(value: str) -> bool:
    return bool(value) and shown(value) == value


def _outcome(call: ChannelDeclaration, lang: str) -> str:
    text = _TEXT[lang]
    stale = tuple(field for field in call.superseded.split(",") if field)
    if call.state == ChannelDeclarationState.RELEASED:
        return text["released"].format(name=shown(call.want_name, lang), holder=call.holder)
    if call.state == ChannelDeclarationState.REJECTED:
        why = PROBLEM_TEXT.get(call.problem, ("", ""))[0 if lang == "zh" else 1].format(holder=call.holder)
        line = text["rejected"].format(what=_what(call, lang, ("name", "task")) or text["call"], why=why)
    else:
        took = tuple(field for field in ("name", "task") if field not in stale)
        what = _what(call, lang, took)
        line = text["applied"].format(what=what) if what else text["applied_nothing"]
    if stale:
        line += " " + text["superseded"].format(what=_what(call, lang, stale))
    return line
