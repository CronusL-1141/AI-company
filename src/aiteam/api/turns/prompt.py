"""What a prompt is answered with: this session's notices, the brief a start still owes it, and what its host adds.

A session's start is recorded before its brief goes out (aiteam.hooks.user_notice, the session
record). A prompt that finds something owed and nobody delivering it delivers it: the
start's own notices as that start would have fetched them (this prompt's wait one prompt), and
the brief as ``decide`` says. Nothing counts as said until the answer went out (``Answer.sent``).

A wake message the session has dealt with already ends its turn at once, and settles nothing of
what a start owes: that waits for a prompt somebody reads the answer of.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from aiteam.api.language import resolve_language
from aiteam.api.turns import brief
from aiteam.api.turns.facts import Answer, Prompt, Session, Wake
from aiteam.api.wake_push import prompt_wake
from aiteam.api.wake_push.observer import TURN_EVENT, observe_turn
from aiteam.clock import utc_now
from aiteam.hooks import user_notice
from aiteam.hooks.agent_watermark import Said
from aiteam.services.notices import ledger
from aiteam.storage.repository import StorageRepository
from aiteam.types import PendingFacts, PendingRequest, PendingResponse

logger = logging.getLogger(__name__)

# The user waits for the answer. Whatever is not there by then is left out and comes with
# the next prompt; well under the hosts' own limit, past which they drop the whole answer.
ANSWER_WITHIN_S = 5.0

# Sessions whose owed start is being delivered, until when. The session record's own mark
# names a process, and here every prompt is answered by the same one.
_delivering: dict[tuple[str, str, str], float] = {}
# Work that missed its answer still runs to its end: a transaction is not cut off halfway.
_late: set[asyncio.Task] = set()


async def answer(repo: StorageRepository, session: Session, prompt: Prompt) -> Answer:
    added = Said(prompt.deliveries.user, tuple(filter(None, (prompt.context_hint, *prompt.deliveries.model))))
    if prompt.orphaned:
        return Answer(_joined(added, await _removed(session)))
    wake = await _woken_by(repo, session, prompt.wake) if prompt.wake else prompt_wake.NONE
    if wake.dealt_with:
        return Answer(stop=True)
    opening = await _open(session)
    owed_start = opening.record.start if opening.owner else None
    source = owed_start["source"] if owed_start else ""
    owes_brief = opening.owner and user_notice.owes_brief(session.host, opening.record, opening.t0, prompt=True)

    until = time.monotonic() + ANSWER_WITHIN_S
    asked = _start(_notices(repo, session, source, wake), "notices")
    gathering = _start(brief.gather(repo, session, opening.record), "brief") if owes_brief else None
    notices, why_not = await _by(until, asked)
    material, _ = await _by(until, gathering) if gathering else (None, "")

    came = user_notice.FETCHED if material else user_notice.ERROR if owes_brief else user_notice.NOT_TRIED
    lines, project = (material.memory_lines, material.place.project_id) if material else (None, None)
    fetched = user_notice.Fetched.of(why_not, start_source=source, pending=notices, located=came, memories=came,
                                     memory_lines=lines, project=project)
    same = not owes_brief or await asyncio.to_thread(user_notice.same_context, session.host, session.id, opening)
    plan = user_notice.decide(session.host, user_notice.PROMPT, opening, fetched, gen_same=same)

    said = [added, Said((), (session.brief.ready if owed_start and notices else "",
                             brief.render(session, material, plan.send),
                             user_notice.OWED_NOTHING_NEW if plan.nothing_new else ""))]
    if notices:
        said.append(Said(tuple(notices.user_text.split("\n")), (notices.model_text,)))
    for entry in plan.lines:
        said.append(own := await _own_line(session, entry))
        if session.one_line and own.user:
            break  # the next one was not said, and waits for the next prompt

    async def sent(reached: bool) -> None:
        if notices and reached:
            await asyncio.to_thread(_note_given, session.host, notices)
        await asyncio.to_thread(user_notice.finish, session.host, session.id, user_notice.settle(
            session.host, user_notice.PROMPT, opening, fetched, plan, delivered=reached))
        if opening.owner:
            _delivering.pop(_key(session), None)

    return Answer(_joined(*said), sent=sent)


def _joined(*parts: Said) -> Said:
    return Said(tuple(line for part in parts for line in part.user if line),
                tuple(text for part in parts for text in part.model if text))


def _key(session: Session) -> tuple[str, str, str]:
    return session.host, session.config_dir, session.id


async def _open(session: Session) -> user_notice.Opening:
    """This prompt's first look at the session record; while another prompt delivers, it owes nothing itself."""
    key, now = _key(session), time.monotonic()
    if _delivering.get(key, 0.0) > now:
        return user_notice.begin_prompt(session.host, "")._replace(me="")
    _delivering[key] = now + user_notice.BUSY_S
    opening = await asyncio.to_thread(user_notice.begin_prompt, session.host, session.id)
    if not opening.owner:
        del _delivering[key]
    return opening


def _start(work: Coroutine[Any, Any, Any], what: str) -> asyncio.Task:
    task = asyncio.create_task(work, name=what)
    _late.add(task)
    task.add_done_callback(_late.discard)
    return task


async def _by(until: float, task: asyncio.Task) -> tuple[Any, str]:
    """What ``task`` came to by ``until`` (monotonic), and why there is nothing: "timeout", "error" or ""."""
    done, _pending = await asyncio.wait({task}, timeout=max(0.0, until - time.monotonic()))
    if not done:
        logger.warning("a prompt's %s took over %.0f s and is left out", task.get_name(), ANSWER_WITHIN_S)
        return None, "timeout"
    if error := task.exception():
        logger.error("a prompt's %s failed", task.get_name(), exc_info=error)
        return None, "error"
    return task.result(), ""


async def _woken_by(repo: StorageRepository, session: Session, wake: Wake) -> prompt_wake.PromptWake:
    return await prompt_wake.read(repo, session_id=session.id, cwd=session.cwd, project_id=session.project,
                                  wake_id=wake.id, proof=wake.proof)


# Where the ledger's request says which config folder the session runs from.
_FOLDER_FACT = {"cc": "config_dir", "codex": "codex_home_dir"}


async def _notices(repo: StorageRepository, session: Session, source: str,
                   wake: prompt_wake.PromptWake) -> PendingResponse:
    """What the ledger has for this prompt, or, with ``source``, for the start it delivers.

    Hook processes leave what they showed in the host's record file; it goes in first, as
    the ledger decides by it what this session has seen.
    """
    host = session.host
    intake = None
    if not source or wake.id:
        intake = await observe_turn(repo, host, session.id, utc_now(), codex_wake_id=wake.id,
                                    codex_project_id=wake.project_id)
    records, inode, end = await asyncio.to_thread(user_notice.unimported, host)
    response = await ledger.pending(repo, PendingRequest(
        host=host, event="SessionStart" if source else TURN_EVENT, source=source, session_id=session.id,
        cwd=session.cwd, project_id=session.project, reader="" if source else session.reader,
        transcript_path=session.transcript,
        context_gen=await asyncio.to_thread(user_notice.context_gen, host, session.id),
        facts=PendingFacts(**{_FOLDER_FACT[host]: session.config_dir}, entrypoint=session.entrypoint,
                           tui_env=session.tui_env, fallback_language=session.language, local_records=records)))
    if inode:
        await asyncio.to_thread(_imported, host, inode, end)
    return prompt_wake.with_intake(response, intake)


def _imported(host: str, inode: int, end: int) -> None:
    user_notice.write_offset(host, inode, end)
    user_notice.rotate(host)
    user_notice.api_up(host)


def _note_given(host: str, notices: PendingResponse) -> None:
    """The notices are out, unless the host's output dropped one of their lines: the ledger learns it next time."""
    lines = notices.user_text.split("\n")
    if notices.delivery_ids and not any(map(user_notice.valid_line, lines)):
        user_notice.record_local(host, "emitted", delivery_ids=notices.delivery_ids[:50], event=TURN_EVENT)


async def _own_line(session: Session, entry: str, seen_at: tuple[str, ...] | None = None) -> Said:
    """A line outside the ledger (it could not be asked, or must not be), once per session."""
    language = (await resolve_language(cwd=session.cwd or None, host=session.host,
                                       fallback_language=session.language or None))["effective"]
    return await asyncio.to_thread(_claim_line, session, entry, language, seen_at)


def _claim_line(session: Session, entry: str, language: str, seen_at: tuple[str, ...] | None) -> Said:
    if user_notice.seen_local(session.host, session.id, entry, events=seen_at):
        return Said()
    line, note = user_notice.render_local(entry, {}, host=session.host, language=language,
                                          entrypoint=session.entrypoint)
    user_notice.record_local(session.host, "local_notice", catalog_id=entry, key=entry, variant="", params={},
                             session_id=session.id, event=TURN_EVENT, language=language, displayed=True)
    return Said((line,), (note,))


async def _removed(session: Session) -> Said:
    """OS is gone from this host: say so once, and owe nothing more. Its brief and notices assume its tools."""
    await asyncio.to_thread(user_notice.cancel_start, session.host, session.id)
    return await _own_line(session, "orphan_main_chain", (TURN_EVENT, "SessionStart:startup"))
