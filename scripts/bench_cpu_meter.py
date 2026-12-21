"""What the API's CPU meter costs: CPU per task step and per request, metered against bare.

Usage: PYTHONPATH=src python3 scripts/bench_cpu_meter.py [--steps N] [--requests N]

Runs a few seconds of single-threaded work in this process only (no server, no port,
no database). Each case runs bare and metered three times, alternating, and reports
the fastest run of each; the difference is the meter's cost. Numbers move with the
machine's load, so report them together with what else was running.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx
from fastapi import FastAPI

from aiteam.api.cpu_meter import CpuMeter
from aiteam.api.request_ledger import CpuMeterMiddleware

ROUNDS = 3


def _label() -> str:
    return "bench"


async def _steps(count: int) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


def _app(meter: CpuMeter | None) -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item}")
    async def item(item: int) -> dict:
        return {"item": item}

    if meter is not None:
        app.add_middleware(CpuMeterMiddleware, meter=meter)
    return app


async def _requests(app: FastAPI, count: int) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
        for index in range(count):
            await client.get(f"/items/{index}")


async def _cpu_of(work: Callable[[], Awaitable[None]], meter: CpuMeter | None) -> float:
    """CPU seconds ``work`` takes on this loop, under ``meter`` when one is given."""
    started = time.process_time()
    if meter is None:
        await asyncio.create_task(work())
    else:
        with meter.installed(asyncio.get_running_loop()):
            await asyncio.create_task(work())
    return time.process_time() - started


async def _compare(work: Callable[[], Awaitable[None]], metered_work: Callable[[], Awaitable[None]],
                   meter: CpuMeter) -> tuple[float, float]:
    bare, metered = [], []
    for _ in range(ROUNDS):
        bare.append(await _cpu_of(work, None))
        metered.append(await _cpu_of(metered_work, meter))
    return min(bare), min(metered)


async def main(steps: int, requests: int) -> None:
    meter = CpuMeter(_label)
    bare, metered = await _compare(lambda: _steps(steps), lambda: _steps(steps), meter)
    print(f"task steps: {steps}")
    print(f"  bare    {bare * 1e9 / steps:8.0f} ns/step")
    print(f"  metered {metered * 1e9 / steps:8.0f} ns/step  (+{(metered - bare) * 1e9 / steps:.0f} ns)")

    bare_app, metered_app = _app(None), _app(meter)
    bare, metered = await _compare(
        lambda: _requests(bare_app, requests), lambda: _requests(metered_app, requests), meter,
    )
    print(f"requests: {requests}")
    print(f"  bare    {bare * 1e6 / requests:8.1f} us/request")
    print(f"  metered {metered * 1e6 / requests:8.1f} us/request  (+{(metered - bare) * 1e6 / requests:.1f} us)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--steps", type=int, default=200_000)
    parser.add_argument("--requests", type=int, default=2_000)
    args = parser.parse_args()
    asyncio.run(main(args.steps, args.requests))
