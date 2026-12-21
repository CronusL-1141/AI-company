"""Withdrawal through a real stdio child using the recorded Codex wire shape."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from aiteam.api.wake_push import codex_withdraw

THREAD = "01900000-0000-7000-8000-000000000001"
WAKE = "01900000-0000-7000-8000-000000000002"
ORDINARY = "01900000-0000-7000-8000-000000000003"
CLIENT = "01900000-0000-7000-8000-000000000004"
TEXT = "完整的点名唤醒模板"

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="Codex stdio fixture uses a script executable"),
]


def item(identifier=WAKE, text=TEXT, **overrides):
    return {
        "id": identifier,
        "clientUserMessageId": CLIENT,
        "input": [{"type": "text", "text": text, "text_elements": []}],
        "responsesapiClientMetadata": None,
        **overrides,
    }


def page(*items, next_cursor=None):
    return {"data": list(items), "nextCursor": next_cursor}


@pytest.fixture
def app_server(tmp_path, monkeypatch):
    monkeypatch.setenv("UNRELATED_PARENT_VARIABLE", "must not reach child")
    binary = tmp_path / "codex"
    trace = tmp_path / "requests.jsonl"
    script = tmp_path / "replies.json"
    pid = tmp_path / "pid"
    env = {
        "HOME": str(tmp_path),
        "CODEX_HOME": str(tmp_path),
        "CODEX_SQLITE_HOME": str(tmp_path),
    }
    binary.write_text(f"#!{sys.executable}\n" + """
import json
import os
import sys
from pathlib import Path

assert sys.argv[1:] == ["app-server", "--stdio", "-c", "analytics.enabled=false"]
assert "UNRELATED_PARENT_VARIABLE" not in os.environ
assert Path.cwd() == Path(os.environ["HOME"])
Path("pid").write_text(str(os.getpid()))
steps = iter(json.loads(Path("replies.json").read_text()))
with Path("requests.jsonl").open("w", buffering=1) as log:
    for line in sys.stdin:
        message = json.loads(line)
        log.write(line)
        expected_method, result = next(steps)
        assert message["method"] == expected_method, message
        if expected_method == "initialize":
            assert message["params"]["capabilities"]["experimentalApi"] is True
        if "id" in message:
            print(json.dumps({"method": "configWarning", "params": {}}), flush=True)
            print(json.dumps({"id": message["id"], "result": result}), flush=True)
""")
    binary.chmod(0o700)

    def configure(*steps):
        script.write_text(json.dumps([
            ["initialize", {"userAgent": "aiteam/0.177.3", "codexHome": env["CODEX_HOME"],
                            "platformFamily": "unix", "platformOs": "macos"}],
            ["initialized", None],
            *steps,
        ]))
        return binary, env, trace, pid

    return configure


def requests(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_old_queue_schema_is_rejected_with_an_actionable_private_log(app_server, caplog):
    # Codex 0.167.0-alpha.4.1 omits this field entirely. It cannot prove an empty value.
    old = item()
    del old["responsesapiClientMetadata"]
    binary, env, trace, _ = app_server(("thread/queue/list", page(old)))

    async def claim(_):
        pytest.fail("An incomplete queue item must never reach claim")

    assert await codex_withdraw.withdraw(binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim) == set()
    assert requests(trace)[-1]["method"] == "thread/queue/list"
    assert "stage=match" in caplog.text and "responsesapiClientMetadata" in caplog.text
    assert TEXT not in caplog.text and CLIENT not in caplog.text


async def test_old_and_current_shapes_in_one_batch_keep_the_old_item_and_log_once(app_server, caplog):
    old = item(ORDINARY, "private unverified text")
    del old["responsesapiClientMetadata"]
    binary, env, trace, _ = app_server(
        ("thread/queue/list", page(old, item())),
        ("thread/queue/list", page(old, item())),
        ("thread/queue/delete", {"deleted": True}),
    )

    async def claim(identifier):
        assert identifier == WAKE
        return True

    expected = {WAKE: frozenset({TEXT}), ORDINARY: frozenset({"private unverified text"})}
    assert await codex_withdraw.withdraw(binary, env, THREAD, expected, claim=claim) == {WAKE}
    assert requests(trace)[-1]["params"]["queuedSubmissionId"] == WAKE
    assert len(caplog.records) == 1 and "stage=match" in caplog.text
    assert "private unverified text" not in caplog.text and TEXT not in caplog.text


async def test_a_missing_id_is_reported_separately_from_a_confirmed_deletion(app_server, caplog):
    binary, env, trace, _ = app_server(
        ("thread/queue/list", page(item())),
        ("thread/queue/list", page(item())),
        ("thread/queue/delete", {"deleted": True}),
    )
    actions = []

    async def absent(identifier):
        actions.append(("absent", identifier))
        return True

    async def claim(identifier):
        actions.append(("claim", identifier))
        return True

    expected = {ORDINARY: frozenset({TEXT}), WAKE: frozenset({TEXT})}
    deleted = await codex_withdraw.withdraw(binary, env, THREAD, expected, claim=claim, on_absent=absent)
    assert actions == [("absent", ORDINARY), ("claim", WAKE)]
    assert deleted == {WAKE} and not caplog.records
    assert [r["params"]["queuedSubmissionId"] for r in requests(trace)
            if r["method"] == "thread/queue/delete"] == [WAKE]


async def test_claim_then_recheck_and_delete_the_exact_wake_id(app_server, caplog):
    ordinary = item(ORDINARY, "an ordinary message")
    wake = item()
    binary, env, trace, _ = app_server(
        ("thread/queue/list", page(ordinary, wake)),
        ("thread/queue/list", page(ordinary, wake)),
        ("thread/queue/delete", {"deleted": True}),
    )

    async def claim(identifier):
        assert identifier == WAKE
        assert [event["method"] for event in requests(trace)] == [
            "initialize", "initialized", "thread/queue/list",
        ]
        return True

    deleted = await codex_withdraw.withdraw(
        binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim,
    )

    assert deleted == {WAKE}
    assert not caplog.records
    assert requests(trace)[-1]["params"] == {"threadId": THREAD, "queuedSubmissionId": WAKE}


@pytest.mark.parametrize(("candidate", "cursor"), [
    (item(ORDINARY), None),
    (item(text=TEXT + "\n"), None),
    (item(input=[{"type": "text", "text": TEXT, "text_elements": []}] * 2), None),
    (item(input=[{"type": "text", "text": TEXT, "text_elements": [{"byte_range": [0, 1]}]}]), None),
    (item(input=[{"type": "text", "text": TEXT}]), None),
    (item(clientUserMessageId=None), None),
    (item(responsesapiClientMetadata={"source": "unverified"}), None),
    (item(), "unknown-next-page"),
])
async def test_ambiguous_or_nonmatching_queue_input_is_never_claimed(app_server, candidate, cursor):
    binary, env, trace, _ = app_server(("thread/queue/list", page(candidate, next_cursor=cursor)))

    async def claim(_):
        pytest.fail("Unverified items must not reach the claim")

    assert await codex_withdraw.withdraw(binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim) == set()
    assert requests(trace)[-1]["method"] == "thread/queue/list"


@pytest.mark.parametrize(("allowed", "post_claim"), [
    (False, ()),
    (True, ()),
    (True, (item(text="another allowed template"),)),
    (True, (item(clientUserMessageId=ORDINARY),)),
])
async def test_denied_claim_or_changed_item_does_not_delete(app_server, allowed, post_claim, caplog):
    steps = [("thread/queue/list", page(item()))]
    if allowed:
        steps.append(("thread/queue/list", page(*post_claim)))
    binary, env, trace, _ = app_server(*steps)

    async def claim(identifier):
        assert identifier == WAKE
        return allowed

    assert await codex_withdraw.withdraw(
        binary, env, THREAD, {WAKE: frozenset({TEXT, "another allowed template"})}, claim=claim,
    ) == set()
    assert [event["method"] for event in requests(trace)].count("thread/queue/list") == len(steps)
    assert "thread/queue/delete" not in {event["method"] for event in requests(trace)}
    assert ("stage=recheck" if allowed else "stage=claim") in caplog.text
    assert TEXT not in caplog.text


async def test_concurrent_dequeue_reported_false_is_not_a_confirmed_withdrawal(app_server, caplog):
    binary, env, trace, _ = app_server(
        ("thread/queue/list", page(item())),
        ("thread/queue/list", page(item())),
        ("thread/queue/delete", {"deleted": False}),
    )

    async def claim(_):
        return True

    assert await codex_withdraw.withdraw(binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim) == set()
    assert requests(trace)[-1]["method"] == "thread/queue/delete"
    assert "stage=delete" in caplog.text


async def test_claim_error_leaves_queue_untouched(app_server, caplog):
    binary, env, trace, _ = app_server(("thread/queue/list", page(item())))

    async def claim(_):
        raise RuntimeError("private claim error")

    assert await codex_withdraw.withdraw(binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim) == set()
    assert requests(trace)[-1]["method"] == "thread/queue/list"
    assert "stage=claim" in caplog.text and "private claim error" not in caplog.text


async def test_oversized_reply_is_discarded_and_child_reaped(app_server, caplog):
    private = "private input that must never be logged"
    binary, env, trace, pid = app_server(("thread/queue/list", page(item(text=private * 10_000))))

    async def claim(_):
        pytest.fail("An oversized reply must not reach the claim")

    assert await codex_withdraw.withdraw(binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim) == set()
    assert requests(trace)[-1]["method"] == "thread/queue/list"
    assert "stage=list" in caplog.text and private not in caplog.text
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


async def test_deadline_cancels_the_claim_and_reaps_the_child(app_server, caplog, production_limits):
    binary, env, trace, pid = app_server(("thread/queue/list", page(item())))
    entered_claim = asyncio.Event()

    async def claim(_):
        entered_claim.set()
        await asyncio.Future()

    async with asyncio.timeout(6):
        assert await codex_withdraw.withdraw(
            binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim,
        ) == set()

    assert entered_claim.is_set()
    assert "stage=claim" in caplog.text and "timeout" in caplog.text
    assert requests(trace)[-1]["method"] == "thread/queue/list"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


async def test_caller_cancellation_propagates_after_reaping_the_child(app_server):
    binary, env, trace, pid = app_server(("thread/queue/list", page(item())))
    entered_claim = asyncio.Event()

    async def claim(_):
        entered_claim.set()
        await asyncio.Future()

    task = asyncio.create_task(codex_withdraw.withdraw(
        binary, env, THREAD, {WAKE: frozenset({TEXT})}, claim=claim,
    ))
    async with asyncio.timeout(6):
        await entered_claim.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert requests(trace)[-1]["method"] == "thread/queue/list"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
