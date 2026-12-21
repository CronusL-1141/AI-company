"""The candidates the research page lists are the repositories a Stage 1 batch sends.

The page once matched its own way (GitHub topics, words of the description) while the
batch picks by the capability tags stored for each repository, so it listed one
repository and sent another. Both now go through one rule
(EcosystemLifecycleService.deep_review_candidates); these tests read the candidates and
send the batch through the real routes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from aiteam.api.app import create_app
from aiteam.api.deps import get_repository, get_scoped_repository
from aiteam.clock import utc_now
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    EcosystemDeepReview,
    EcosystemRepoProfile,
    EcosystemRepoTag,
    EcosystemStageStatus,
    EcosystemTag,
    EcosystemTagCategory,
)

PROJECT = "proj-ecosystem-research"
TAGS = ["memory_system", "mcp"]
CANDIDATES = "/api/ecosystem/lifecycle/candidates?tags=memory_system&tags=mcp&min_stars=1000"


@pytest.fixture
async def service(migrated_db_url) -> AsyncIterator[AsyncClient]:
    repo = StorageRepository(db_url=migrated_db_url, project_scope=PROJECT)
    await repo.init_db()
    await _seed(repo)
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_scoped_repository] = lambda: repo
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client
    await close_db()


async def _seed(repo: StorageRepository) -> None:
    """Two repositories due a review carry both tags; around them, by stars, the ones a
    batch leaves out: worded like the tags but not tagged, tagged without a shallow
    scan, inactive, already reviewed, carrying one tag only, below the stars floor."""
    tag_ids = {}
    for name in TAGS:
        await repo.upsert_tag(EcosystemTag(name=name, category=EcosystemTagCategory.CAPABILITY))
        tag_ids[name] = (await repo.get_tag_by_name(name)).id
    for short, stars, tags, facts in (
        ("first", 9000, TAGS, {}),
        ("worded", 8800, [], {"description": "A memory system for MCP", "topics": ["memory_system", "mcp"]}),
        ("unscanned", 8500, TAGS, {"shallow_summary": ""}),
        ("inactive", 8000, TAGS, {"is_active": False}),
        ("reviewed", 7000, TAGS, {}),
        ("one-tag", 6000, TAGS[:1], {}),
        ("second", 5000, TAGS, {}),
        ("small", 500, TAGS, {}),
    ):
        facts = {"shallow_summary": f"what {short} is for", **facts}
        await repo.upsert_ecosystem_profile(EcosystemRepoProfile(
            id=f"repo-{short}", project_id=PROJECT, repo_full_name=f"owner/{short}", name=short, owner="owner",
            stars=stars, last_scanned_at=utc_now(), **facts))
        for name in tags:
            await repo.add_repo_tag(EcosystemRepoTag(project_id=PROJECT, repo_id=f"repo-{short}", tag_id=tag_ids[name]))
    await repo.create_deep_review(EcosystemDeepReview(
        project_id=PROJECT, repo_id="repo-reviewed", stage_status=EcosystemStageStatus.ARCHITECTURE_DONE))


async def _candidates(client: AsyncClient) -> list[str]:
    response = await client.get(CANDIDATES)
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["total"] == len(answer["profiles"])
    return [row["repo_full_name"] for row in answer["profiles"]]


async def _send(client: AsyncClient, limit: int, repo_ids: list[str] | None = None) -> list[str]:
    body = {"tags": TAGS, "min_stars": 1000, "limit": limit, **({"repo_ids": repo_ids} if repo_ids is not None else {})}
    response = await client.post("/api/ecosystem/lifecycle/request_batch", json=body)
    assert response.status_code == 200, response.text
    return [intent["repo_full_name"] for intent in response.json()["intents"]]


async def test_the_candidates_are_the_tagged_repositories_a_batch_sends(service):
    # Then only the two tagged repositories due a review are listed, most stars first
    listed = await _candidates(service)
    assert listed == ["owner/first", "owner/second"]
    # When as many as are listed are sent, Then exactly those go, though others with the tags rank between them
    assert await _send(service, limit=len(listed)) == listed
    # And once sent they are no longer candidates
    assert await _candidates(service) == []


async def test_the_picked_candidates_are_the_ones_sent(service):
    # When the user picks the second candidate only, Then that one goes, not the first by stars
    assert await _send(service, limit=1, repo_ids=["repo-second"]) == ["owner/second"]
    assert await _candidates(service) == ["owner/first"]
    # And a picked repository the batch would not send is not sent
    assert await _send(service, limit=1, repo_ids=["repo-worded"]) == []


async def test_the_candidates_are_paged_and_need_a_tag(service):
    response = await service.get(f"{CANDIDATES}&limit=1")
    assert [row["id"] for row in response.json()["profiles"]] == ["repo-first"]
    assert response.json()["total"] == 2
    assert (await service.get("/api/ecosystem/lifecycle/candidates")).status_code == 400
    assert (await service.get(f"{CANDIDATES}&limit=101")).status_code == 422
