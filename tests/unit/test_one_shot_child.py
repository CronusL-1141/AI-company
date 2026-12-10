"""A one-shot child whose output nobody reads any more still ends with its exchange.

asyncio reports a child's exit only once its pipes are closed, and stops reading a
pipe whose buffer is full. A child that had filled stdout when its exchange timed
out or was cancelled left the task hanging after the kill, its PID gone but its pipes
open, until someone read them to the end (review of task 79ba5f70).
"""

from __future__ import annotations

import asyncio

import pytest

from aiteam import one_shot_child
from aiteam.one_shot_child import OneShotChildError

from ._child_probes import exists, open_fds

# Writes to stdout without end and reads nothing.
FLOOD = "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)\n"


async def _backlogged(child) -> None:
    """Until asyncio stops reading the child's stdout: its buffer is full and the pipe fills behind it."""
    reader = child._process.stdout  # asyncio pauses the pipe once this reader holds twice its limit
    async with asyncio.timeout(10):
        while not reader._paused:
            assert not reader.at_eof(), "the child ended before it filled its pipe"
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("ending", ["timeout", "cancel"])
async def test_an_exchange_ended_amid_unread_output_reaps_the_child_and_closes_its_pipes(monkeypatch, ending):
    monkeypatch.setattr(one_shot_child, "_BOOT", FLOOD)
    before = open_fds()
    replying = asyncio.Event()
    children = []

    async def exchange():
        async with one_shot_child.started("flood", what="flood") as child:
            children.append(child)
            await _backlogged(child)
            replying.set()
            # Times out before reading anything, or is cancelled while it encodes the request.
            await child.reply({}, set(), timeout=0 if ending == "timeout" else 30)

    task = asyncio.create_task(exchange())
    ready = asyncio.create_task(replying.wait())
    await asyncio.wait({ready, task}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
    ready.cancel()
    if task.done() and not replying.is_set():
        task.result()  # raises why the child never filled its pipe
    assert replying.is_set(), "the child never filled its pipe"
    if ending == "cancel":
        task.cancel()
    done, _ = await asyncio.wait({task}, timeout=5)
    assert task in done, f"the {ending} left the task waiting on the killed child's pipes"
    if ending == "timeout":
        with pytest.raises(OneShotChildError) as failure:
            task.result()
        assert failure.value.kind == "timeout"
    else:
        assert task.cancelled()
    (child,) = children
    assert not exists(child.pid), "the child was not reaped"
    assert open_fds() <= before, "a pipe to the child is still open"
