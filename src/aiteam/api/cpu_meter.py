"""CPU time of the API process by unit of work: background task, request, named stretch.

The API runs background loops beside its requests and nothing measured either
(docs/architecture-optimization-design.md 2.4, 3.3 B1). The meter charges the
event-loop CPU of each task step to the unit the task works for, and the CPU of
thread-pool work to the unit that submitted it, in buckets its creator labels
(the request ledger labels them by hour and rolls each closed one up with that
hour's request counts).

* Every task created on the metered loop runs its coroutine through
  ``_MeteredCoroutine``, which reads the thread's CPU clock around each step and
  charges the unit in the task's context. A task created outside any unit gets
  its own, keyed by its coroutine (``task StateReaper._reap_loop``), so every
  background loop is measured without touching it; the tasks it spawns inherit
  its unit.
* ``unit()`` gives a stretch of a task a unit keyed when it ends (a request,
  keyed by its route once the router has matched); ``scope(name)`` gives it one
  keyed up front (``scope state_reaper.watermark_backfill``).
* The loop's default executor (``asyncio.to_thread``) charges each piece of
  work to the unit that submitted it.

Not split by unit: database worker threads (aiosqlite, one per connection),
anyio worker threads (sync endpoints and dependencies) and child processes. Each
bucket carries the process total, the loop thread total and the reaped children
total, so what the units do not cover stays visible.

Overhead: two thread-clock reads and one monotonic read per task step. Inert
until ``installed`` on a loop; the API installs it for its lifespan.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextvars
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

# How often a step checks the bucket label; bucket edges are this exact.
_POLL_NS = 1_000_000_000
_thread_ns = time.thread_time_ns
_monotonic_ns = time.monotonic_ns


class _Unit:
    """What a stretch of work charges. Holds its own sums while its key is unknown."""

    __slots__ = ("meter", "key", "loop_ns", "thread_ns")

    def __init__(self, meter: CpuMeter, key: str | None) -> None:
        self.meter = meter
        self.key = key
        self.loop_ns = 0
        self.thread_ns = 0


_current: contextvars.ContextVar[_Unit | None] = contextvars.ContextVar("aiteam_cpu_unit", default=None)


def _ms(ns: int) -> float:
    return round(ns / 1_000_000, 1)


def _children_ns() -> int:
    times = os.times()
    return int((times.children_user + times.children_system) * 1_000_000_000)


class _Bucket:
    """One label's sums, and the clocks it opened with."""

    __slots__ = ("label", "keys", "clocks")

    def __init__(self, label: str, clocks: tuple[int, int, int, int]) -> None:
        self.label = label
        self.keys: dict[str, list[int]] = {}  # key -> [units started, loop ns, thread ns]
        self.clocks = clocks  # monotonic, process, children, loop thread (ns)

    def sums(self, key: str) -> list[int]:
        sums = self.keys.get(key)
        if sums is None:
            sums = self.keys[key] = [0, 0, 0]
        return sums

    def close(self, clocks: tuple[int, int, int, int]) -> dict[str, Any]:
        mono, process, children, loop = (now - then for now, then in zip(clocks, self.clocks, strict=True))
        return {
            "span_s": round(mono / 1_000_000_000, 1),
            "process_ms": _ms(process),
            "children_ms": _ms(children),
            "loop_ms": _ms(loop),
            "keys": {
                key: {"n": n, "loop_ms": _ms(loop_ns), "thread_ms": _ms(thread_ns)}
                for key, (n, loop_ns, thread_ns) in sorted(self.keys.items())
            },
        }


def _merge(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Two closed buckets of one label (a rotation inside the hour, then the rest of it)."""
    merged = {name: round(first[name] + second[name], 1) for name in ("span_s", "process_ms", "children_ms", "loop_ms")}
    keys = {key: dict(values) for key, values in first["keys"].items()}
    for key, values in second["keys"].items():
        into = keys.setdefault(key, {"n": 0, "loop_ms": 0.0, "thread_ms": 0.0})
        for name, value in values.items():
            into[name] = round(into[name] + value, 1) if name != "n" else into[name] + value
    merged["keys"] = dict(sorted(keys.items()))
    return merged


class CpuMeter:
    """Per-unit CPU sums in labelled buckets; all bookkeeping runs on the metered loop."""

    def __init__(self, label: Callable[[], str]) -> None:
        self._label = label
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: int | None = None  # the metered loop's thread
        self._previous_factory: Any = None
        self._bucket: _Bucket | None = None
        self._closed: dict[str, dict[str, Any]] = {}
        self._next_poll = 0
        # Thread CPU clock at the start of the running step (or its last checkpoint).
        self._step_started: int | None = None

    @property
    def active(self) -> bool:
        return self._loop is not None

    @contextmanager
    def installed(self, loop: asyncio.AbstractEventLoop) -> Iterator[None]:
        """Meter the tasks and default-executor work of ``loop`` until the block exits.

        One loop at a time: a second install while one is active changes nothing.
        Sums not taken by the time the block exits are dropped.
        """
        if self._loop is not None:
            yield
            return
        self._loop = loop
        self._thread = threading.get_ident()
        self._previous_factory = loop.get_task_factory()
        self._bucket = _Bucket(self._label(), self._clocks())
        self._next_poll = time.monotonic_ns() + _POLL_NS
        loop.set_task_factory(self._create_task)
        _meter_default_executor(loop)
        try:
            yield
        finally:
            # What was not rolled up by now goes with the meter: the API's exit flush
            # (aiteam.api.deps) runs inside this block.
            loop.set_task_factory(self._previous_factory)
            self._previous_factory = None
            self._bucket = None
            self._closed = {}
            self._step_started = None
            self._loop = self._thread = None

    # -- units -----------------------------------------------------------------

    @contextmanager
    def scope(self, name: str) -> Iterator[None]:
        """Charge this stretch of the current task, and what it spawns, to ``scope <name>``.

        For coroutines on the metered loop; elsewhere (or not installed) it does nothing.
        """
        with self._entered(f"scope {name}"):
            yield

    @contextmanager
    def unit(self) -> Iterator[_Unit]:
        """Charge this stretch to a unit whose key is set on the yielded object before it ends."""
        unit = _Unit(self, None)
        with self._entered(unit):
            yield unit
        self._settle(unit)

    @contextmanager
    def _entered(self, unit: _Unit | str) -> Iterator[None]:
        if self._bucket is None or threading.get_ident() != self._thread:
            yield  # not installed, or not on the metered loop: nothing to time
            return
        if isinstance(unit, str):
            self._bucket.sums(unit)[0] += 1
            unit = _Unit(self, unit)
        self._checkpoint()
        token = _current.set(unit)
        try:
            yield
        finally:
            self._checkpoint()
            _current.reset(token)

    def _settle(self, unit: _Unit) -> None:
        """Move a finished unit's own sums under its key; later charges (tasks it spawned) go there too."""
        if self._bucket is None or unit.key is None:
            return
        sums = self._bucket.sums(unit.key)
        sums[0] += 1
        sums[1] += unit.loop_ns
        sums[2] += unit.thread_ns
        unit.loop_ns = unit.thread_ns = 0

    def _task_unit(self, coro: Any) -> _Unit:
        key = f"task {getattr(coro, '__qualname__', None) or type(coro).__name__}"
        assert self._bucket is not None
        self._bucket.sums(key)[0] += 1
        return _Unit(self, key)

    # -- charging ----------------------------------------------------------------

    def _charge(self, unit: _Unit | None, loop_ns: int, thread_ns: int) -> None:
        if unit is None or unit.meter is not self or self._bucket is None:
            return
        if unit.key is None:
            unit.loop_ns += loop_ns
            unit.thread_ns += thread_ns
            return
        sums = self._bucket.sums(unit.key)
        sums[1] += loop_ns
        sums[2] += thread_ns

    def _checkpoint(self) -> None:
        """Charge the running step so far to the current unit, before the unit changes."""
        started = self._step_started
        if started is None:
            return
        now = _thread_ns()
        self._charge(_current.get(), now - started, 0)
        self._step_started = now

    def _end_step(self) -> None:
        """Charge the step that ``_MeteredCoroutine`` started (its clock is in ``_step_started``)."""
        started = self._step_started
        self._step_started = None
        if started is None:
            return  # uninstalled while the step ran
        self._charge(_current.get(), _thread_ns() - started, 0)
        mono = _monotonic_ns()
        if mono >= self._next_poll:
            self._poll(mono)

    def _post_thread_cpu(self, unit: _Unit, thread_ns: int) -> None:
        """From a worker thread: hand the CPU of its work to the loop, where all sums live."""
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._charge, unit, 0, thread_ns)
        except RuntimeError:
            pass  # the loop closed while the work ran; nothing is left to roll it up

    # -- buckets -----------------------------------------------------------------

    def poll(self) -> None:
        """Close the open bucket now if its label has passed (the ledger calls this before a rollover)."""
        if self._bucket is None:
            return
        self._checkpoint()
        self._poll(time.monotonic_ns())

    def _poll(self, mono: int) -> None:
        self._next_poll = mono + _POLL_NS
        label = self._label()
        if self._bucket is not None and label != self._bucket.label:
            self._rotate_to(label)

    def rotate(self) -> None:
        """Close the open bucket now (exit), opening the next one under the current label."""
        if self._bucket is None:
            return
        self._checkpoint()
        self._rotate_to(self._label())

    def _rotate_to(self, label: str) -> None:
        assert self._bucket is not None
        clocks = self._clocks()
        closed = self._bucket.close(clocks)
        previous = self._closed.get(self._bucket.label)
        self._closed[self._bucket.label] = closed if previous is None else _merge(previous, closed)
        self._bucket = _Bucket(label, clocks)

    def closed_labels(self) -> list[str]:
        return list(self._closed)

    def take(self, label: str) -> dict[str, Any] | None:
        """The closed bucket of ``label``, removed from the meter; None if there is none."""
        return self._closed.pop(label, None)

    def snapshot(self) -> dict[str, Any] | None:
        """The open bucket so far (it stays open); None when not installed."""
        if self._bucket is None:
            return None
        self._checkpoint()
        return {"label": self._bucket.label, **self._bucket.close(self._clocks())}

    @staticmethod
    def _clocks() -> tuple[int, int, int, int]:
        # Read on the loop thread: the last clock is the loop thread's own.
        return time.monotonic_ns(), time.process_time_ns(), _children_ns(), time.thread_time_ns()

    # -- task factory ---------------------------------------------------------------

    def _create_task(self, loop: asyncio.AbstractEventLoop, coro: Any, *,
                     context: contextvars.Context | None = None, **options: Any) -> asyncio.Future[Any]:
        """``options``: what else ``create_task`` was given (name, eager_start), which a loop hands to its factory
        from Python 3.13.3 on; before that it sets the name itself."""
        if context is None:
            context = contextvars.copy_context()
            if context.get(_current) is None and self._bucket is not None:
                context.run(_current.set, self._task_unit(coro))
        # An explicit context is the caller's to share: it is used as given.
        wrapped = _MeteredCoroutine(coro, self)
        if self._previous_factory is not None:
            return self._previous_factory(loop, wrapped, context=context, **options)
        return asyncio.Task(wrapped, loop=loop, context=context, **options)


class _MeteredCoroutine(collections.abc.Coroutine):
    """A task's coroutine, timed step by step on the thread CPU clock.

    Everything else (``cr_frame``, ``cr_running``, ``__qualname__``, ...) is the
    wrapped coroutine's: anyio reads a task's coroutine state to decide where a
    cancellation goes.
    """

    __slots__ = ("_coro", "_meter")

    def __init__(self, coro: Any, meter: CpuMeter) -> None:
        self._coro = coro
        self._meter = meter

    def send(self, value: Any) -> Any:
        meter = self._meter
        if meter._step_started is not None or meter._bucket is None:
            return self._coro.send(value)  # nested in another step, or uninstalled: not ours to time
        meter._step_started = _thread_ns()
        try:
            return self._coro.send(value)
        finally:
            meter._end_step()

    def throw(self, *args: Any) -> Any:
        meter = self._meter
        if meter._step_started is not None or meter._bucket is None:
            return self._coro.throw(*args)
        meter._step_started = _thread_ns()
        try:
            return self._coro.throw(*args)
        finally:
            meter._end_step()

    def close(self) -> None:
        self._coro.close()

    def __await__(self) -> Any:
        return self._coro.__await__()

    def __getattr__(self, name: str) -> Any:
        if name in _MeteredCoroutine.__slots__:
            raise AttributeError(name)  # not set yet: never look it up on the wrapped coroutine
        return getattr(self._coro, name)

    def __repr__(self) -> str:
        return repr(self._coro)


class _MeteredExecutor(ThreadPoolExecutor):
    """asyncio's default executor (same thread names and size), charging each piece of
    work to the unit of the task that submitted it."""

    def __init__(self) -> None:
        super().__init__(thread_name_prefix="asyncio")

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        unit = _current.get()  # read on the submitting (loop) thread, in the task's context
        if unit is None or not unit.meter.active:
            return super().submit(fn, *args, **kwargs)
        return super().submit(_timed, unit, fn, args, kwargs)


def _timed(unit: _Unit, fn: Callable[..., Any], args: tuple, kwargs: dict) -> Any:
    started = time.thread_time_ns()
    try:
        return fn(*args, **kwargs)
    finally:
        unit.meter._post_thread_cpu(unit, time.thread_time_ns() - started)


# Loops whose default executor is already the metered one (installed once per loop:
# the loop shuts its default executor down when it closes).
_EXECUTOR_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def _meter_default_executor(loop: asyncio.AbstractEventLoop) -> None:
    if loop in _EXECUTOR_LOOPS:
        return
    loop.set_default_executor(_MeteredExecutor())
    _EXECUTOR_LOOPS.add(loop)
