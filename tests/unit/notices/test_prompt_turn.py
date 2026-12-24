"""What the service answers a prompt with (aiteam.api.turns.prompt), and what becomes of it when it is not read.

That it says what the hook processes said is tests/integration/test_cc_hook_entries.py; here
is what one process answering for every session adds: two prompts at once, a slow part, an
answer nobody got.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from aiteam.api.turns import brief, prompt
from aiteam.api.turns.facts import Prompt, Session
from aiteam.clock import utc_now
from aiteam.hooks import user_notice
from aiteam.hooks.agent_watermark import Said
from aiteam.services.notices import ledger
from aiteam.types import PendingResponse

NOTICE = "[AI Team OS] 有一条未读点名"


@pytest.fixture
async def session(repo, tmp_path, monkeypatch) -> Session:
    """A session of a project with one direction memory, whose start found no service."""
    folder = tmp_path / "project"
    folder.mkdir()
    project = await repo.create_project("widget", root_path=str(folder))
    await repo.create_memory("project", project.id, "注释用英文", kind="constraint")
    monkeypatch.setattr(prompt, "_delivering", {})
    user_notice.begin_start("cc", "s1", "startup", take_busy=False)
    return Session(host="cc", id="s1", cwd=str(folder), config_dir=str(tmp_path / "config"), reader="leader-cc",
                   entrypoint="cli", language="zh_CN.UTF-8")


@pytest.fixture
def notices(monkeypatch) -> list:
    """Stands for the ledger: one line for whoever asks. What it was asked."""
    asked = []

    async def pending(_repo, request):
        asked.append(request)
        return PendingResponse(user_text=NOTICE, model_text="未读一条", delivery_ids=["d1"], language="zh")

    monkeypatch.setattr(ledger, "pending", pending)
    return asked


def given() -> list[str]:
    """The deliveries on record as shown."""
    records, _inode, _end = user_notice.unimported("cc")
    return [one for record in records if record["kind"] == "emitted" for one in record["delivery_ids"]]


async def test_what_was_not_read_is_given_again(repo, session, notices):
    unread = await prompt.answer(repo, session, Prompt())
    assert "注释用英文" in "\n".join(unread.said.model) and unread.said.user == (NOTICE,)
    assert given() == [], "said only once it went out"
    await unread.sent(False)
    assert given() == []

    read = await prompt.answer(repo, session, Prompt())
    assert read.said == unread.said
    # The start's notices were asked for as that start's; the ledger keeps them until they are on record.
    assert [(request.event, request.source) for request in notices] == [
        ("SessionStart", "startup"), ("UserPromptSubmit", "")]
    await read.sent(True)
    assert given() == ["d1"]

    after = await prompt.answer(repo, session, Prompt())
    assert after.said.model == ("未读一条",), "the brief is in the context now"
    assert notices[-1].reader == "leader-cc" and notices[0].reader == "", "a start counts no unread mentions"


async def test_of_two_prompts_at_once_one_brings_the_owed_brief(repo, session, notices):
    first, second = await asyncio.gather(
        prompt.answer(repo, session, Prompt()), prompt.answer(repo, session, Prompt()))
    briefs = ["注释用英文" in "\n".join(answer.said.model) for answer in (first, second)]
    assert sorted(briefs) == [False, True]
    assert sorted(request.source for request in notices) == ["", "startup"]
    # Delivering ends with the answer, whether it was read or not.
    await (first if briefs[0] else second).sent(False)
    third = await prompt.answer(repo, session, Prompt())
    assert "注释用英文" in "\n".join(third.said.model)


async def test_another_sessions_prompt_does_not_wait_for_it(repo, session, notices):
    user_notice.begin_start("cc", "s2", "startup", take_busy=False)
    answers = await asyncio.gather(*(
        prompt.answer(repo, one, Prompt()) for one in (session, replace(session, id="s2"))))
    assert all("注释用英文" in "\n".join(answer.said.model) for answer in answers)


async def test_a_slow_part_is_left_out_and_comes_with_the_next_prompt(repo, session, notices, monkeypatch):
    """The user waits for the answer, and past its limit the host drops all of it."""
    released, finished = asyncio.Event(), []
    gather = brief.gather

    async def slow(*args):
        await released.wait()
        finished.append(await gather(*args))
        return finished[-1]

    monkeypatch.setattr(brief, "gather", slow)
    monkeypatch.setattr(prompt, "ANSWER_WITHIN_S", 0.2)
    late = await prompt.answer(repo, session, Prompt(context_hint="[CONTEXT WARNING] 85%"))
    assert late.said.user == (NOTICE,)
    assert "[CONTEXT WARNING] 85%" in late.said.model and "注释用英文" not in "\n".join(late.said.model)
    await late.sent(True)
    [cut_off] = prompt._late
    released.set()
    await cut_off
    assert finished, "what missed the answer is not cut off halfway"
    monkeypatch.setattr(prompt, "ANSWER_WITHIN_S", 60.0)
    assert "注释用英文" in "\n".join((await prompt.answer(repo, session, Prompt())).said.model)


async def test_a_failing_ledger_leaves_the_rest_of_the_answer(repo, session, monkeypatch, caplog):
    async def broken(_repo, _request):
        raise RuntimeError("no ledger today")

    monkeypatch.setattr(ledger, "pending", broken)
    answer = await prompt.answer(repo, session, Prompt(deliveries=Said((NOTICE,), ("交付说明",))))
    assert answer.said.user == (NOTICE,)
    assert answer.said.model[0] == "交付说明" and "注释用英文" in answer.said.model[1]
    assert "no ledger today" in caplog.text


async def _raise(*_args):
    raise RuntimeError("not today")


async def test_a_host_that_shows_one_line_is_not_told_a_second_one(repo, session, notices, monkeypatch):
    working = ledger.pending
    monkeypatch.setattr(ledger, "pending", _raise)
    monkeypatch.setattr(brief, "gather", _raise)

    async def lines(one: Session) -> int:
        """How many come once neither the notices nor the brief could be had often enough to say so."""
        user_notice.begin_start(one.host, one.id, "startup", take_busy=False)
        for _ in range(user_notice.MISSES_TO_SAY):
            answer = await prompt.answer(repo, one, Prompt())
            await answer.sent(True)
        return len(answer.said.user)

    codex, other = (replace(session, host="codex", id=name, one_line=True) for name in ("s2", "s3"))
    assert await lines(session) == 2 and await lines(codex) == 1
    said = [user_notice.seen_local("codex", codex.id, entry) for entry in ("notices_delayed", "context_delayed")]
    assert said == [True, False], "what was not said is not taken for said"
    monkeypatch.setattr(ledger, "pending", working)
    assert await lines(other) == 1, "the ledger's line is the one"
    assert not user_notice.seen_local("codex", other.id, "context_delayed")


async def test_the_project_a_registration_names_goes_before_its_folders(repo, session, notices):
    other = await repo.create_project("gadget", root_path="/elsewhere")
    await repo.create_memory("project", other.id, "注释用中文", kind="constraint")
    text = "\n".join((await prompt.answer(repo, replace(session, project=other.id), Prompt())).said.model)
    assert "注释用中文" in text and "注释用英文" not in text and "gadget" in text
    assert notices[-1].project_id == other.id


async def test_the_parts_come_in_a_fixed_order(repo, session, notices):
    answer = await prompt.answer(repo, session, Prompt("水位", Said(("[AI Team OS] 交付",), ("交付说明",))))
    assert answer.said.user == ("[AI Team OS] 交付", NOTICE)
    context, delivered, whole, unread = answer.said.model
    assert (context, delivered, unread) == ("水位", "交付说明", "未读一条") and "注释用英文" in whole


async def test_a_host_os_was_removed_from_hears_it_once_and_is_owed_nothing(repo, session, notices):
    first = await prompt.answer(repo, session, Prompt(orphaned=True))
    assert "插件已卸载或停用" in first.said.user[0] and notices == []
    again = await prompt.answer(repo, session, Prompt(orphaned=True))
    assert again.said == Said()
    assert user_notice.current_start("cc", "s1") is None


async def test_the_records_hook_processes_left_go_to_the_ledger_once(repo, session, notices):
    user_notice.record_local("cc", "emitted", delivery_ids=["from-the-start"], event="SessionStart:startup",
                             at=utc_now().timestamp())
    await prompt.answer(repo, session, Prompt())
    await prompt.answer(repo, session, Prompt())
    first, second = (request.facts.local_records for request in notices)
    assert [record["delivery_ids"] for record in first] == [["from-the-start"]] and second == []
