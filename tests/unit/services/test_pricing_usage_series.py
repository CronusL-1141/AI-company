"""A plan limit that resets early does not change what a day came to (task 5d463ec0).

From session logs to both pages: the production recorder reads, prices and adds up, and
the overview's amounts and the plan page are asked for over HTTP.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import httpx
from fastapi import FastAPI

from aiteam.api.deps import get_repository
from aiteam.api.routes import pricing_usage
from aiteam.storage.repository import StorageRepository

from .._codex_plan import WEEK, account_key, new_recorder, observe, page, served, session, write

FIRST = account_key("first")


async def days(url: str) -> dict[str, dict]:
    """The last week's amounts as the overview page receives them, by local date."""
    app = FastAPI()
    app.include_router(pricing_usage.router)
    app.dependency_overrides[get_repository] = lambda: StorageRepository(db_url=url)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.get("/api/pricing/usage-series", params={"grain": "day", "span": 7})
    assert reply.status_code == 200, reply.text[:300]
    return {bucket["start"]: bucket["values"] for bucket in reply.json()["data"]["buckets"]}


async def test_a_day_with_an_early_reset_counts_both_sides_and_the_plan_page_only_the_later(shared):
    # Given yesterday, when the week's limit reset at 12:30 although it had five days to go; $10 per million tokens
    noon = datetime.fromtimestamp(shared.now.timestamp()).replace(hour=12, minute=0, second=0) - timedelta(days=1)
    at = lambda minutes: (noon + timedelta(minutes=minutes)).astimezone(shared.now.tzinfo)  # noqa: E731
    before, after = at(0) + timedelta(days=5), at(30) + WEEK
    write(shared.sessions / "main.jsonl", session("main", at(-120)),
          served("a", at(-60), before, thread="main", tokens=200_000),
          served("b", at(20), before, thread="main", tokens=50_000),
          served("c", at(45), after, thread="main", tokens=3_000),
          served("d", at(120), after, thread="main", tokens=2_000))
    await observe(shared.url, FIRST, 80, before, at=at(10))
    await observe(shared.url, FIRST, 1, after, at=at(60))
    await observe(shared.url, FIRST, 2, after, at=shared.now)

    # When the overview's amounts and the plan page are read
    recorder = new_recorder(shared.url, shared.default)
    (plan,) = await page(shared.url, recorder, FIRST)
    day = (await days(shared.url))[noon.date().isoformat()]
    await recorder.stop()

    # Then the day is the sum of both parts, $2.50 and $0.05, and the plan page has only the part after the reset
    assert Decimal(day["codex:gpt-6-astra"]["amount_usd"]) == Decimal("2.55")
    assert (Decimal(plan["delta_usd"]), plan["priced_request_count"]) == (Decimal("0.05"), 2)
