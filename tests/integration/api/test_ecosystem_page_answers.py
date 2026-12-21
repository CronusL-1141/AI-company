"""The ecosystem pages are tested against the service's own answers.

dashboard/tests/more-pages.test.mjs renders the repository list, a repository's page and
the shallow scan batches from dashboard/tests/fixtures/ecosystem-answers.json. This side
records that file from the real routes, so a page cannot pass on fields the service
never sends (a list card once showed fetch failures the list did not carry, and a
repository's relations linked to /ecosystem/undefined).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from aiteam.api.app import create_app
from aiteam.api.deps import get_repository, get_scoped_repository
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import (
    EcosystemDeepReview,
    EcosystemRelation,
    EcosystemRepoProfile,
    EcosystemRepoTag,
    EcosystemShallowBatch,
    EcosystemStageStatus,
    EcosystemTag,
    EcosystemTagCategory,
)

RECORD = Path(__file__).resolve().parents[3] / "dashboard/tests/fixtures/ecosystem-answers.json"
PROJECT = "proj-ecosystem-pages"
AT = datetime(2026, 11, 2, 8, 30, tzinfo=UTC)

# The addresses the pages ask (dashboard/src/api/ecosystem.ts), by the name the Dashboard's tests use.
REQUESTS = {
    "list": "/api/ecosystem/profiles?limit=100&facet_counts=true",
    "repo_full": "/api/ecosystem/profiles/repo-alpha/full",
    "batches": "/api/ecosystem/shallow_batches?limit=50",
    "candidates": "/api/ecosystem/lifecycle/candidates?tags=memory_system&tags=mcp&min_stars=1000&limit=50",
    "tags": "/api/ecosystem/tags",
}


@pytest.fixture
async def service(migrated_db_url) -> AsyncIterator[tuple[AsyncClient, StorageRepository]]:
    repo = StorageRepository(db_url=migrated_db_url, project_scope=PROJECT)
    await repo.init_db()
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_scoped_repository] = lambda: repo
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client, repo
    await close_db()


def _profile(name: str, stars: int, **facts) -> EcosystemRepoProfile:
    owner, short = name.split("/")
    facts = {"topics": ["agents"], "last_commit_at": AT - timedelta(days=3), **facts}
    return EcosystemRepoProfile(
        id=f"repo-{short}", project_id=PROJECT, repo_full_name=name, name=short, owner=owner,
        stars=stars, language="Python", one_line_summary=f"{short} in one line",
        last_scanned_at=AT, first_seen_at=AT, **facts,
    )


async def _seed(repo: StorageRepository) -> None:
    """A researched repository related both ways; one whose fetches keep failing while its
    stage has not failed, one whose shallow scan failed and has gone quiet, one gone, one
    made private and archived, one due a review; batches of every status; and two tags,
    which the researched repository and the one due a review carry."""
    for profile in (
        _profile("owner/alpha", 5000, shallow_summary="What alpha is for, at length.",
                 topics=["mcp", "agent", "memory", "skills", "claude", "cli"]),
        _profile("owner/beta", 4000, fetch_failure_count=3, last_fetch_error="GitHub answered 502 three times"),
        _profile("owner/gamma", 3000, topics=["agent"], last_commit_at=AT - timedelta(days=400)),
        _profile("owner/delta", 2000, is_deleted=True, last_fetch_error="GitHub answered 404", needs_deep_review=True),
        _profile("owner/epsilon", 1000, is_private_now=True, is_archived=True, last_active_status="archived"),
        _profile("owner/zeta", 1500, shallow_summary="What zeta is for, at length."),
    ):
        await repo.upsert_ecosystem_profile(profile)
    for name in ("memory_system", "mcp"):
        tag = EcosystemTag(id=f"tag-{name}", name=name, category=EcosystemTagCategory.CAPABILITY, created_at=AT)
        await repo.upsert_tag(tag)
        for repo_id in ("repo-alpha", "repo-zeta"):
            await repo.add_repo_tag(EcosystemRepoTag(
                id=f"{tag.id}-{repo_id}", project_id=PROJECT, repo_id=repo_id, tag_id=tag.id, created_at=AT))
    for repo_id, stage in (("repo-alpha", EcosystemStageStatus.ARCHITECTURE_DONE),
                           ("repo-gamma", EcosystemStageStatus.SHALLOW_FAILED)):
        await repo.create_deep_review(EcosystemDeepReview(
            id=f"review-{repo_id}", project_id=PROJECT, repo_id=repo_id, stage_status=stage, created_at=AT))
    await repo.add_relation(EcosystemRelation(
        id="relation-out", project_id=PROJECT, from_repo_id="repo-alpha", to_repo_id="repo-beta",
        relation_type="depends_on", evidence="imports beta", confidence=0.8))
    await repo.add_relation(EcosystemRelation(
        id="relation-in", project_id=PROJECT, from_repo_id="repo-gamma", to_repo_id="repo-alpha",
        relation_type="forks", confidence=1.0))
    for n, status in enumerate(("pending_approval", "running", "completed", "completed", "cancelled")):
        stamp = AT.replace(day=AT.day + n)
        await repo.create_shallow_batch(EcosystemShallowBatch(
            id=f"batch-{n}", project_id=PROJECT, triggered_by="user", trigger_reason="weekly look",
            candidates_count=30, status=status, created_at=stamp, updated_at=stamp))


async def test_the_recorded_answers_are_what_the_service_answers(service, tmp_path):
    client, repo = service
    await _seed(repo)
    actual = {}
    for name, path in REQUESTS.items():
        response = await client.get(path)
        assert response.status_code == 200, response.text
        actual[name] = response.json()

    if actual != json.loads(RECORD.read_text(encoding="utf-8") if RECORD.exists() else "null"):
        fresh = tmp_path / RECORD.name
        fresh.write_text(json.dumps(actual, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        pytest.fail(f"{RECORD.name} no longer says what the service answers. Look at the difference; if it is "
                    f"meant, copy {fresh} over it and run the Dashboard's tests.")


async def test_the_batch_counts_are_of_every_batch_not_the_page(service):
    client, repo = service
    await _seed(repo)
    answer = (await client.get("/api/ecosystem/shallow_batches?limit=2&offset=2")).json()
    assert [batch["id"] for batch in answer["batches"]] == ["batch-2", "batch-1"]
    assert answer["total"] == 5
    assert answer["status_counts"] == {"pending_approval": 1, "running": 1, "completed": 2, "cancelled": 1}


async def test_a_retry_forgets_the_failed_fetches_and_only_them(service):
    # Given a repository whose fetches keep failing, and one that is gone
    client, repo = service
    await _seed(repo)
    # When the user retries both
    for repo_id in ("repo-beta", "repo-delta"):
        response = await client.post(f"/api/ecosystem/profiles/{repo_id}/retry", json={"reason": "manual_retry"})
        # Then the answer says what was done, the failures cleared, and promises no scan: the shallow
        # queue still leaves out inactive, deleted and private repositories
        assert response.status_code == 200
        assert response.json() == {"success": True, "repo_id": repo_id, "repo_full_name": f"owner/{repo_id[5:]}",
                                   "reason": "manual_retry", "fetch_failure_count": 0, "last_fetch_error": ""}
    # Then the list and the repository page, read again, show no failure; gone stays gone (the scanner finds it again)
    listed = {row["id"]: row for row in (await client.get(REQUESTS["list"])).json()["profiles"]}
    for repo_id, gone in (("repo-beta", False), ("repo-delta", True)):
        profile = (await client.get(f"/api/ecosystem/profiles/{repo_id}/full")).json()["profile"]
        for seen in (listed[repo_id], profile):
            assert (seen["fetch_failure_count"], seen["last_fetch_error"], seen["is_deleted"]) == (0, "", gone)
    assert (await client.post("/api/ecosystem/profiles/repo-none/retry", json={})).status_code == 404
