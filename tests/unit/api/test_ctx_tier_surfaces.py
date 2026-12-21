"""Every API surface carrying a context watermark carries its reuse tier, ``ctx_tier`` (task 04f7fab1).

The Dashboard colours a watermark by this tier and holds no threshold of its own;
the tier is hook_core's ``watermark_tier``, the only place the two lines are spelt.
Agents are written to a file database and read back over HTTP, as the agent page
and the team card read them.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api.deps import get_manager, get_repository
from aiteam.api.routes import agents, teams
from aiteam.hooks import hook_core
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.types import LaneUsage

REPO_ROOT = Path(__file__).resolve().parents[3]

# Name -> (context tokens, the tier the Dashboard must be told). The sizes sit on
# both sides of each line and come from hook_core, so no number is spelt here.
SAMPLES = {
    "unmeasured": (None, None),
    "below-the-reuse-line": (hook_core.CTX_REUSE_MAX_TOKENS - 1, "reuse"),
    "on-the-reuse-line": (hook_core.CTX_REUSE_MAX_TOKENS, "small_only"),
    "below-the-handoff-line": (hook_core.CTX_HANDOFF_TOKENS - 1, "small_only"),
    "on-the-handoff-line": (hook_core.CTX_HANDOFF_TOKENS, "handoff"),
}


@pytest.fixture
async def client(tmp_path: Path, migrated_db) -> AsyncIterator[tuple[httpx.AsyncClient, StorageRepository]]:
    db_url = migrated_db(tmp_path / 'tier.db')
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    manager = TeamManager(repository=repo, memory=MemoryStore(repository=repo))
    app = FastAPI()
    app.include_router(teams.router)
    app.include_router(agents.router)
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_manager] = lambda: manager
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False,
        ) as http:
            yield http, repo
    finally:
        await get_engine(db_url).dispose()


async def _team_with_samples(repo: StorageRepository) -> str:
    team = await repo.create_team(name="tier-team", mode="coordinate")
    for name, (tokens, _tier) in SAMPLES.items():
        agent = await repo.create_agent(team_id=team.id, name=name, role="builder")
        if tokens is not None:
            await repo.update_agent(agent.id, ctx_tokens=tokens, ctx_window=1_000_000,
                                    ctx_pct=tokens / 10_000)
    return team.id


@pytest.mark.parametrize("route", ["/api/teams/{team}/agents", "/api/teams/{team}/status"])
async def test_agent_routes_carry_the_tier(client, route):
    http, repo = client
    team_id = await _team_with_samples(repo)
    response = await http.get(route.format(team=team_id))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    rows = data if isinstance(data, list) else data["agents"]
    assert {row["name"]: row["ctx_tier"] for row in rows} == {
        name: tier for name, (_tokens, tier) in SAMPLES.items()}


async def test_the_tier_is_never_stored(client):
    """ctx_tier is derived on the way out: a stored row changes tier when only its tokens change."""
    http, repo = client
    team_id = await _team_with_samples(repo)
    [agent] = [a for a in await repo.list_agents(team_id) if a.name == "below-the-reuse-line"]
    await repo.update_agent(agent.id, ctx_tokens=hook_core.CTX_HANDOFF_TOKENS)
    rows = (await http.get(f"/api/teams/{team_id}/agents")).json()["data"]
    assert {row["name"]: row["ctx_tier"] for row in rows}["below-the-reuse-line"] == "handoff"


@pytest.mark.parametrize("name", list(SAMPLES))
def test_a_lane_carries_the_tier(name):
    tokens, tier = SAMPLES[name]
    assert LaneUsage(ctx_tokens=tokens).model_dump(mode="json")["ctx_tier"] == tier


def test_the_dashboard_knows_exactly_hook_cores_tiers():
    """The frontend's CtxTier union names the tiers watermark_tier returns, no more, no fewer."""
    source = (REPO_ROOT / "dashboard" / "src" / "types" / "index.ts").read_text(encoding="utf-8")
    union = re.search(r"export type CtxTier = ([^;]+);", source)
    assert union, "dashboard/src/types/index.ts has no CtxTier"
    assert set(re.findall(r"'([a-z_]+)'", union.group(1))) == {
        hook_core.TIER_REUSE, hook_core.TIER_SMALL_ONLY, hook_core.TIER_HANDOFF}
