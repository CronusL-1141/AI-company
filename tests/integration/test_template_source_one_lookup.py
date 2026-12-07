"""A matrix of design §10.4 A: install states x readers, one lookup that only knows the running package.

Every reader - the template list and get-by-name (through the real API), the
/os-doctor diagnosis, compose (the CLI, as run from Bash) and the name index - must
name the tree :func:`agent_template_registry.shipped` names, whatever the session,
the config folder's plugin records or a --plugin-dir say. The wheel layout is the
package's ``aiteam/_shipped/`` (pyproject force-include), emulated by pointing
``WHEEL_ASSETS`` at a copy; the source layout is ``plugin/`` beside the package.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.assets.os_manifest import build_claude_manifest
from aiteam.cli.app import app as cli
from aiteam.services import agent_template_registry as registry
from aiteam.storage.repository import StorageRepository

ROOT = Path(__file__).resolve().parents[2]
SOURCE_TREE = ROOT / "plugin"
RELEASE = ROOT / "tests" / "fixtures" / "agent-templates-v1.17.1"
SHIPPED = sorted(path.stem for path in (SOURCE_TREE / "agents").glob("*.md"))


def _assets(folder: Path, marker: str = "") -> Path:
    """The four shipped assets as a wheel carries them; ``marker`` goes into builder's fixed text."""
    for part in ("agents", "agent-templates"):
        shutil.copytree(SOURCE_TREE / part, folder / part)
    (folder / "config").mkdir(parents=True)
    for name in ("agent-template-ledger.json", "agent-template-aliases.json"):
        shutil.copy2(SOURCE_TREE / "config" / name, folder / "config" / name)
    if marker:
        source = folder / "agent-templates" / "builder.md"
        source.write_text(source.read_text(encoding="utf-8").replace("不加特判", marker), encoding="utf-8")
    return folder


def _record(config: Path, plugin: Path, **extra) -> None:
    (config / "plugins").mkdir(parents=True, exist_ok=True)
    (config / "plugins" / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
        "ai-team-os@ai-team-os": [{"installPath": str(plugin), **extra}]}}), encoding="utf-8")


def _old_plugin(folder: Path) -> Path:
    """A v1.17.1 plugin: that release's 25 templates, no ledger, no template sources."""
    shutil.copytree(RELEASE, folder / "agents")
    return folder


def _state(name: str, tmp_path: Path, monkeypatch) -> Path | None:
    """Set up install state ``name``; returns the tree every reader must name (None: no assets)."""
    config = tmp_path / "config"
    (config / "agents").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".aiteam").mkdir(parents=True)  # the data folder the API runs on (never created at run time)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(registry, "WHEEL_ASSETS", tmp_path / "site-packages" / "aiteam" / "_shipped")
    if name == "wheel":
        monkeypatch.setattr(registry, "PLUGIN_AGENTS_DIR", tmp_path / "site-packages" / "plugin" / "agents")
        return _assets(registry.WHEEL_ASSETS, "WHEEL-ASSETS")
    if name == "marketplace-user-plugin":  # the plugin's MCP pip-installed its own checkout: the source layout
        _record(config, SOURCE_TREE.parent, scope="user")
        (config / "hooks" / "ai-team-os").mkdir(parents=True)
        (config / "hooks" / "ai-team-os" / ".chain-owner.json").write_text('{"installed_by": "plugin"}')
    elif name == "source-with-old-plugin-record":
        _record(config, _old_plugin(tmp_path / "cache" / "ai-team-os-1.17.1"), scope="user")
    elif name == "plugin-dir":
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(_assets(tmp_path / "elsewhere", "PLUGIN-DIR")))
    elif name == "project-plugin-elsewhere":
        _record(config, _old_plugin(tmp_path / "other-project-plugin"), scope="project",
                projectPath=str(tmp_path / "other-project"))
    elif name == "incomplete":
        tree = _assets(tmp_path / "site-packages" / "plugin")
        (tree / "config" / "agent-template-ledger.json").unlink()
        monkeypatch.setattr(registry, "PLUGIN_AGENTS_DIR", tree / "agents")
        return tree
    elif name == "no-assets":
        monkeypatch.setattr(registry, "PLUGIN_AGENTS_DIR", tmp_path / "site-packages" / "plugin" / "agents")
        return None
    else:
        assert name == "source"
    return SOURCE_TREE


def _api(tmp_path: Path, monkeypatch) -> tuple[dict, dict, dict]:
    """(list, get builder, the template panel's list) from the real API, the request naming the session's folder."""
    async def call() -> tuple[dict, dict, dict]:
        repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path}/api.db")
        await repo.init_db()
        monkeypatch.setattr(deps, "_repository", repo)  # repository and event bus swapped as a set
        monkeypatch.setattr(deps, "_event_bus", EventBus(repo=repo))
        headers = {"X-CC-Config-Dir": str(tmp_path / "config"), "X-CC-Plugin-Root": str(tmp_path / "elsewhere")}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1",
                                     headers=headers) as client:
            return ((await client.get("/api/agent-templates")).json(),
                    (await client.get("/api/agent-templates/builder")).json(),
                    (await client.get("/api/agents-config")).json())

    return asyncio.run(call())


def _compose(tmp_path: Path) -> tuple[int, str, str]:
    project = tmp_path / "project"
    (project / ".claude" / "agent-slots").mkdir(parents=True)
    (project / ".claude" / "agent-slots" / "builder.md").write_text(
        "---\ntemplate: builder\n---\n\n## commit\n- x\n", encoding="utf-8")
    result = CliRunner().invoke(cli, ["agents", "compose", "--project", str(project)])
    composed = project / ".claude" / "agents" / "builder.md"
    return result.exit_code, result.output, composed.read_text(encoding="utf-8") if composed.exists() else ""


STATES = ("source", "wheel", "marketplace-user-plugin", "source-with-old-plugin-record", "plugin-dir",
          "project-plugin-elsewhere", "incomplete", "no-assets")


@pytest.mark.parametrize("name", STATES)
def test_every_reader_names_the_running_packages_own_tree(name, tmp_path, monkeypatch) -> None:
    expected = _state(name, tmp_path, monkeypatch)
    tree = registry.shipped()
    assert tree.root == expected
    listed, builder, panel = _api(tmp_path, monkeypatch)
    diagnosis = registry.installed_template_status()
    backed_up = sorted(rel for rel in build_claude_manifest().files if rel.startswith("agents/"))
    code, output, composed = _compose(tmp_path)
    index = registry.template_name_index()
    plugin = listed["sources"]["plugin"]

    if expected is None or tree.problem:  # incomplete or nothing: one sentence, said by every reader
        assert tree.problem and plugin["problem"] == tree.problem
        assert diagnosis == {"status": "unavailable", "reason": tree.problem}
        assert builder["problem"] == tree.problem and index.problem == tree.problem  # get-by-name and aliases too
        assert panel["problem"] == tree.problem and tree.problem in output  # the panel; compose warns or fails
        assert backed_up == (sorted(f"agents/{p.name}" for p in (expected / "agents").glob("*.md")) if expected else [])
        if expected is None:
            assert listed["templates"] == [] and "error" in builder and code == 1 and tree.problem in output
        else:  # the files that are there still list; compose still has its sources
            assert sorted(t["filename"] for t in listed["templates"]) == SHIPPED and code == 0
        return
    assert plugin["dir"] == str(expected / "agents") and "problem" not in plugin
    assert "problem" not in builder and index.problem == "" and panel["problem"] == ""
    assert backed_up == sorted(f"agents/{name}.md" for name in SHIPPED)  # the asset backup's list of OS files
    assert sorted(t["filename"] for t in listed["templates"]) == SHIPPED
    assert builder["content"] == (expected / "agents" / "builder.md").read_text(encoding="utf-8")
    assert diagnosis["shipped"] == str(expected / "agents")
    assert diagnosis["install"] == ("plugin" if name == "marketplace-user-plugin" else "source")
    assert ("missing" in diagnosis["counts"]) is (name != "marketplace-user-plugin")
    assert code == 0, output
    assert ("WHEEL-ASSETS" in composed) is (name == "wheel") and "PLUGIN-DIR" not in composed
    assert set(SHIPPED) <= index.current | {"builder"} and "backend-architect" in index.retired
