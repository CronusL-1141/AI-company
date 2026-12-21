"""The time-bucketed ledger as its writers leave it, and the overview page's requests over it.

Rows go into the database the client serves and are read back through the routes. "Now" is
noon of a fixed local day; every boundary comes from this machine's own clock (a naive
``datetime`` is local), so the cases hold in any zone.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

from aiteam.api import deps
from aiteam.clock import from_timestamp
from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentModel, PricingUsageBucketModel, UsageTimeBucketModel
from aiteam.types import TOKEN_LAYERS
from aiteam.usage_tally import bucket_epoch

TODAY = date(2026, 12, 16)
CC, CODEX = "claude-code", "codex"


def local(day: date, hour: int = 0, minute: int = 0) -> int:
    """The instant this machine's clock shows that wall time, as an epoch second."""
    return int(datetime(day.year, day.month, day.day, hour, minute).timestamp())


def days_ago(count: int) -> date:
    return TODAY - timedelta(days=count)


class Page:
    """The database the page reads, and the page's requests."""

    def __init__(self, client) -> None:
        self._client = client
        self._rows = 0

    def add(self, row) -> None:
        async def write():
            async with get_session(deps.get_repository().db_url) as session:
                session.add(row)

        asyncio.get_event_loop().run_until_complete(write())

    def used(self, at: int, *, harness: str = CODEX, model: str = "m-1", project: str | None = None, node: str = "",
             requests: int = 1, layers: tuple[int | None, ...] = (10, 2, 0, 5), written: int | None = None,
             amount: int | None = None, priced: int | None = None, assumed: int = 0) -> None:
        """One ledger row: ``requests`` replies in the quarter hour of ``at``.

        ``amount`` (10^-12 dollars) adds its row of prices, for all the replies or ``priced`` of them.
        """
        self._rows += 1
        if amount is not None or priced is not None:
            self.add(PricingUsageBucketModel(
                source_id=f"source-{self._rows}", bucket_epoch=bucket_epoch(at), model=model, service_tier="",
                amount_pico_usd=amount, priced_requests=requests if priced is None else priced,
                assumed_tier_requests=assumed, origin_node=node,
            ))
        self.add(UsageTimeBucketModel(
            source_id=f"source-{self._rows}", bucket_epoch=bucket_epoch(at), model=model, service_tier="",
            **dict(zip(TOKEN_LAYERS, layers, strict=True)), requests=requests, harness=harness, project_id=project,
            origin_node=node, measured_at=from_timestamp(at if written is None else written),
        ))

    def opened(self, at: int, last: int | None = None, *, harness: str | None = CC, project: str | None = None,
               node: str = "", role: str = "worker", excluded: str | None = None) -> None:
        """One agents row: a session or dispatch begun at ``at`` and last active at ``last``."""
        self._rows += 1
        self.add(AgentModel(
            id=f"agent-{self._rows}", team_id="t", name=f"a{self._rows}", role=role, harness=harness,
            project_id=project, origin_node=node, attribution_exclusion=excluded,
            created_at=from_timestamp(at), last_active_at=from_timestamp(at if last is None else last),
        ))

    def read(self, expect: int = 200, path: str = "/api/usage/series", **query) -> dict:
        response = self._client.get(path, params=query)
        assert response.status_code == expect, response.text
        return response.json()["data"] if expect == 200 else response.json()

    def days(self, **query) -> dict[str, dict]:
        """The year by day, each bucket by its date."""
        return {bucket["start"]: bucket for bucket in self.read(grain="day", span=365, **query)["buckets"]}
