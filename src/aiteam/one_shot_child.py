"""One-shot child interpreters for work that must not run on the API's event loop.

A child runs ``<module>.child_main`` once: it reads one JSON request from stdin and
writes one JSON object to stdout. It imports that module from the parent's own
source tree (argv[1]), so both sides run the same code whatever the child's
sys.path would find first.

Leaving ``started`` kills a child still running, takes in what is left in its
pipes and reaps it, whatever ended the exchange: the reply, the timeout, an error or
the cancelled task. So no child outlives the task that started it, and a cancelled
task leaves no zombie, no open pipe and no worker thread waiting on a child. The
request and the reply, which grows with what the child reads, are encoded and
decoded in a worker thread; the child itself is driven from the event loop.

A child must not leave a process of its own holding its stdout or stderr: its pipes
then reach their end only when that process lets go of them, and leaving ``started``
waits until they do. The children started here only read, compute and write, and
start no process.

Standard library only: the storage layer and the services both start children.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

ChildFailure = Literal["start", "timeout", "exit", "malformed"]

_BOOT = (
    "import importlib, sys; sys.path.insert(0, sys.argv[1]); "
    "importlib.import_module(sys.argv[2]).child_main()"
)
_PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])


class OneShotChildError(RuntimeError):
    """A one-shot child failed to start, timed out, exited non-zero or returned garbage.

    ``kind`` says which, for a caller that must not repeat the message: the message
    of an exit quotes the end of the child's stderr.
    """

    def __init__(self, message: str, *, kind: ChildFailure) -> None:
        super().__init__(message)
        self.kind: ChildFailure = kind


class OneShotChild:
    """A started child, sent its request once."""

    def __init__(self, process: asyncio.subprocess.Process, what: str) -> None:
        self._process = process
        self._what = what

    @property
    def pid(self) -> int:
        return self._process.pid

    async def reply(self, request: dict[str, Any], keys: set[str], *, timeout: float) -> dict[str, Any]:
        """Send ``request``; the child's JSON object, which must hold at least ``keys``.

        Past ``timeout`` seconds the child is given up on; leaving ``started`` kills it.
        """
        what = self._what
        sent = await asyncio.to_thread(json.dumps, request)
        try:
            async with asyncio.timeout(timeout):
                stdout, stderr = await self._process.communicate(sent.encode())
        except TimeoutError:
            raise OneShotChildError(f"{what} killed after {timeout}s", kind="timeout") from None
        if self._process.returncode != 0:
            tail = (stderr or b"").decode(errors="replace")[-500:].strip()
            raise OneShotChildError(f"{what} exited {self._process.returncode}: {tail}", kind="exit")
        try:
            result = await asyncio.to_thread(json.loads, stdout)
            if not isinstance(result, dict) or not keys <= result.keys():
                raise ValueError("missing keys")
            return result
        except ValueError as exc:
            raise OneShotChildError(f"{what} returned a malformed result: {exc}", kind="malformed") from exc


@asynccontextmanager
async def started(module: str, *, what: str) -> AsyncIterator[OneShotChild]:
    """Start ``module.child_main`` in a fresh interpreter; ``what`` names the job in errors.

    On leaving, a child still running is killed, and the child is reaped (see ``_reap``).
    """
    if not sys.executable:
        raise OneShotChildError(f"no interpreter to start the {what}", kind="start")
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _BOOT, _PACKAGE_ROOT, module,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise OneShotChildError(f"{what} could not start: {exc}", kind="start") from exc
    try:
        yield OneShotChild(process, what)
    finally:
        # Shielded: a second cancel must not leave the child unreaped or its pipes open.
        await asyncio.shield(_reap(process))


async def _reap(process: asyncio.subprocess.Process) -> None:
    """Kill the child if it still runs, take in its pipes to their end, and wait for it.

    Waiting alone can hang: asyncio reports a child's exit only once its pipes are
    closed, and a pipe nobody reads any more (a cancelled or timed-out exchange) stops
    being read when its buffer fills, so it never reaches its end. A half-sent
    request is dropped. The pipes end when the child does (see the module's note on
    a child's own processes).
    """
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):  # it ended on its own meanwhile
            process.kill()
    if process.stdin is not None and not process.stdin.transport.is_closing():
        process.stdin.transport.abort()
    outputs = [stream.read() for stream in (process.stdout, process.stderr) if stream is not None]
    await asyncio.gather(*outputs, process.wait())


async def run_child(
    module: str, request: dict[str, Any], keys: set[str], *, what: str, timeout: float,
) -> dict[str, Any]:
    """Run ``module.child_main`` once on ``request`` (see ``OneShotChild.reply``)."""
    async with started(module, what=what) as child:
        return await child.reply(request, keys, timeout=timeout)
