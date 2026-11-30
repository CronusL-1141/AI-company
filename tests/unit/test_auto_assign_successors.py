"""The task matcher with the work-shape templates (task 0daeae48, final review).

Tasks are still tagged the way the retired templates were named ("backend", "qa",
"sre"). An idle agent of the template that took over a retired one's work (the
successor table, ``plugin/config/agent-template-aliases.json``) answers to those
tags, read back from the database through ``TaskMatcher.find_matches``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiteam.loop.auto_assign import TaskMatcher

ROOT = Path(__file__).resolve().parents[2]
ALIASES = json.loads((ROOT / "plugin" / "config" / "agent-template-aliases.json").read_text(encoding="utf-8"))
FAMILY_PREFIXES = {"engineering", "testing", "management", "support", "specialized"}


@pytest.fixture(autouse=True)
def _own_config_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)


async def _match(repo, roles: list[str], tags: list[str]) -> str | None:
    """The role of the idle agent the matcher picks for one pending task tagged ``tags``."""
    team = await repo.create_team("matcher", "coordinate")
    agents = {(await repo.create_agent(team.id, f"agent-{i}", role)).id: role for i, role in enumerate(roles)}
    await repo.create_task(team.id, "a task", tags=tags)
    matches = await TaskMatcher(repo).find_matches(team.id)
    return agents[matches[0]["agent_id"]] if matches else None


def _retired_words() -> list[tuple[str, str]]:
    """(tag word, successor) for every word a retired template's file name carried."""
    pairs = []
    for stem, successor in sorted(ALIASES["successors"].items()):
        if successor and successor != stem:
            pairs += [(word, successor) for word in stem.split("-") if word not in FAMILY_PREFIXES]
    return pairs


@pytest.mark.parametrize(("tag", "successor"), _retired_words(), ids=lambda value: str(value))
async def test_every_tag_a_retired_template_answered_to_reaches_its_successor(db_repository, tag,
                                                                               successor) -> None:
    assert await _match(db_repository, [successor], [tag]) == successor


@pytest.mark.parametrize(("tag", "expected"), [
    ("backend", "builder"), ("frontend", "builder"), ("devops", "builder"), ("database", "builder"),
    ("qa", "reviewer"), ("security", "reviewer"), ("code-reviewer", "reviewer"),
    ("sre", "researcher"), ("performance", "researcher"),
    ("workflow-architect", "architect"), ("software-architect", "architect"),
])
async def test_the_work_shapes_split_the_old_tags_between_them(db_repository, tag, expected) -> None:
    roles = ["builder", "reviewer", "researcher", "architect"]
    assert await _match(db_repository, roles, [tag]) == expected


async def test_a_plugin_namespaced_role_answers_like_the_plain_one(db_repository) -> None:
    assert await _match(db_repository, ["ai-team-os:builder"], ["backend"]) == "ai-team-os:builder"


async def test_an_unrelated_tag_matches_nobody(db_repository) -> None:
    assert await _match(db_repository, ["builder", "reviewer"], ["zzz-unrelated"]) is None
