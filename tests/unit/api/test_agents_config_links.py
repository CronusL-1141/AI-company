"""The template panel (/api/agents-config) reads through links and never writes through one (design §10.4 B).

Driven over HTTP against the real route; every assertion reads the disk back.
"""

from __future__ import annotations

import os

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api.routes import agents_config
from aiteam.services import agent_template_ledger, agent_template_registry


@pytest.fixture()
def own(monkeypatch, tmp_path):
    folder = tmp_path / "own"
    folder.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


async def _request(method: str, path: str, **kwargs) -> httpx.Response:
    app = FastAPI()
    app.include_router(agents_config.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.request(method, path, **kwargs)


async def test_a_save_lands_in_a_plain_agents_folder(own):
    response = await _request("PUT", "/api/agents-config/mine.md", json={"name": "mine", "prompt": "hello"})
    assert response.status_code == 200
    assert (own / "agents" / "mine.md").read_text(encoding="utf-8").endswith("hello")


async def test_an_agents_folder_that_is_a_link_is_never_written(own, tmp_path):
    elsewhere = tmp_path / "dotfiles-agents"
    elsewhere.mkdir()
    os.symlink(elsewhere, own / "agents")
    response = await _request("PUT", "/api/agents-config/mine.md", json={"name": "mine", "prompt": "hello"})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert str(own / "agents") in detail["message"] and str(elsewhere) in detail["message"]
    assert detail["content"].endswith("hello")  # what to save by hand
    assert list(elsewhere.iterdir()) == []


async def test_a_template_that_is_a_link_is_read_through_but_not_written(own, tmp_path):
    (own / "agents").mkdir()
    target = tmp_path / "kept.md"
    original = "---\nname: mine\ntools: Read\n---\n\nold\n"
    target.write_text(original, encoding="utf-8")
    os.symlink(target, own / "agents" / "mine.md")
    response = await _request("PUT", "/api/agents-config/mine.md", json={"name": "mine", "prompt": "new"})
    assert response.status_code == 409
    assert "tools: Read" in response.json()["detail"]["content"]  # the read followed the link
    assert target.read_text(encoding="utf-8") == original and (own / "agents" / "mine.md").is_symlink()


async def test_the_listing_reports_the_lookups_problem(own, monkeypatch, tmp_path):
    incomplete = agent_template_ledger.Shipped(tmp_path / "plugin", "安装不完整（测试）：缺 agent-templates/")
    monkeypatch.setattr(agent_template_registry, "shipped", lambda: incomplete)
    monkeypatch.setattr(agents_config, "shipped", lambda: incomplete)
    response = await _request("GET", "/api/agents-config")
    assert response.status_code == 200 and response.json()["problem"] == incomplete.problem


def test_the_default_model_is_not_written_through_a_settings_link(own, tmp_path):
    from aiteam.api import model_discovery

    kept = tmp_path / "dotfiles-settings.json"
    kept.write_text('{"theme": "dark"}\n', encoding="utf-8")
    os.symlink(kept, own / "settings.json")
    result = model_discovery.set_default_model("some-model")
    assert result["ok"] is False and str(kept) in result["error"] and "some-model" in result["error"]
    assert kept.read_text(encoding="utf-8") == '{"theme": "dark"}\n' and (own / "settings.json").is_symlink()
    assert not (own / "settings.json.bak-aiteam").exists()
