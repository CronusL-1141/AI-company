"""E33 with the real hooks against an isolated real API process (docs/user-notice-design.md E33).

The API runs from a copy of this package laid out as a wheel installs it, the template
sources beside it in aiteam/_shipped/ (pyproject's force-include), so an installed
template source can change the way an OS update changes it without touching the
checkout. The project is this repo's own: its fill files composed for Claude and Codex,
the Claude side byte for byte the committed .claude/agents (less the hand-written
project-only agents, which nothing composes). One template source
changes and nobody recomposes: the next session start in the project says so, once
across sessions, starts, resumes and prompts; the delivery is read back from a new API
process; recomposing clears the notice. Claude Code and Codex each run their own hooks.

Nothing reaches port 8000 or the real HOME (LiveAPI).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from testlib import script_module

from aiteam.services import agent_compose
from tests.integration.test_codex_notice_hooks_live import hook as codex_hook
from tests.integration.test_user_notice_hooks_live import ROOT, LiveAPI, _context, _lines, _plain

CATALOG_ID = "project_agents_behind"
PROJECT_ONLY = frozenset(script_module("check_project_agents").PROJECT_ONLY)  # hand-written, never composed (I23)
# pyproject's wheel force-include: what aiteam/_shipped/ carries.
WHEEL_ASSETS = ("agents", "agent-templates", "config/agent-template-ledger.json",
                "config/agent-template-aliases.json")
CC_LINE = "[AI Team OS] 这个项目的 1 个合成 agent 落后于已装的模板，仍按旧正文派工。对 Claude 说「重新合成项目 agent」"
CC_RETIRED_LINE = ("[AI Team OS] 这个项目的 2 个合成 agent 落后于已装的模板，其中 1 个的模板已退役。"
                   "对 Claude 说「重新合成项目 agent」")
CODEX_LINE = ("[AI Team OS] 这个项目的 1 个合成 agent 落后于已装的模板。Codex 只在受信任的项目里加载项目角色。"
              "对 Codex 说「重新合成项目 agent」")


def _installed(tmp_path: Path) -> Path:
    """This package as a wheel installs it; returns the installed template sources."""
    site = tmp_path / "site-packages"
    shutil.copytree(ROOT / "src" / "aiteam", site / "aiteam")
    for relative in WHEEL_ASSETS:
        source, target = ROOT / "plugin" / relative, site / "aiteam" / "_shipped" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copyfile(source, target)
    return site / "aiteam" / "_shipped" / "agent-templates"


def _isolated(api: LiveAPI) -> dict[str, str]:
    """Every folder the API and the hooks resolve, inside this test's folder, whatever the shell has set.

    LiveAPI starts from this process's environment: an inherited AITEAM_DATA_DIR,
    CLAUDE_CONFIG_DIR or CODEX_HOME would let the hooks read and advance the
    developer's real notice records (the local record offsets) and installs.
    """
    home, scratch = api.home, api.tmp_path
    return {"HOME": str(home), "AITEAM_DATA_DIR": str(home / ".aiteam"), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "CODEX_HOME": str(home / ".codex"), "XDG_STATE_HOME": str(scratch / "xdg-state"),
            "AITEAM_STATE_DIR": str(scratch / "state"), "AITEAM_CODEX_STATE_DIR": str(scratch / "codex-state"),
            "AITEAM_DIAGNOSTICS_DIR": str(scratch / "diagnostics"),
            "AITEAM_UNREAD_AUDIT_PATH": str(scratch / "unread-audit.jsonl")}


@pytest.fixture()
def live(tmp_path):
    """An isolated API running from the wheel-shaped copy; (api, installed template sources)."""
    api = LiveAPI(tmp_path)
    templates = _installed(tmp_path)
    api.env.update(PYTHONPATH=str(templates.parents[2]), **_isolated(api))
    api.start()
    try:
        yield api, templates
    finally:
        api.stop()
        api.client.close()


def _this_repo(api: LiveAPI, templates: Path) -> Path:
    """This repo's fill files composed from the installed template sources; registered (no E07 offer)."""
    project = api.tmp_path / "project"
    shutil.copytree(ROOT / ".claude" / "agent-slots", project / ".claude" / "agent-slots")
    (project / ".codex").mkdir()
    agent_compose.write_project_plan(agent_compose.plan_project(project, templates))
    composed = project / ".claude" / "agents"
    committed = [path for path in (ROOT / ".claude" / "agents").iterdir() if path.stem not in PROJECT_ONLY]
    assert sorted(path.name for path in composed.iterdir()) == sorted(path.name for path in committed)
    assert all((composed / path.name).read_bytes() == path.read_bytes()
               for path in committed), "the committed composition, byte for byte"
    created = api.client.post("/api/projects", json={"name": "this-repo", "root_path": str(project)})
    assert created.status_code == 201, created.text
    return project


def _change_installed_template(templates: Path) -> None:
    """An OS update changes one installed template source; nobody recomposes."""
    source = templates / "builder.md"
    source.write_text(source.read_text(encoding="utf-8") + "\n<!-- a newer release -->\n", encoding="utf-8")


def _times_said(outputs: list[dict], line: str) -> int:
    return sum(line in _plain(item) for output in outputs for item in _lines(output))


def _read_back(api: LiveAPI, project: Path, session: str, event: str) -> str:
    """After a restart: one open notice about this folder, delivered once, to ``session`` at ``event``.

    Any other notice of the folder (an earlier set) is cleared.
    """
    api.restart()
    notices = {key: row for key, row in api.notices().items() if row["catalog_id"] == CATALOG_ID}
    [key] = [key for key, row in notices.items() if row["status"] == "active"]
    assert all(row["status"] == "cleared" for other, row in notices.items() if other != key)
    assert notices[key]["folder"] == str(project.resolve())
    rows = api.client.get(f"/api/notices/{key}").json()["deliveries"]
    assert [(row["session_id"], row["event"]) for row in rows] == [(session, event)]
    assert rows[0]["emitted_at"] and rows[0]["confirmed_at"]
    return key


def test_claude_code_says_it_once_until_the_project_is_recomposed(live):
    api, templates = live
    project = _this_repo(api, templates)
    assert _times_said([api.start_hook("e33-s0", "startup", project)], "合成 agent 落后") == 0

    _change_installed_template(templates)
    first = api.start_hook("e33-s1", "startup", project)
    assert CC_LINE in {_plain(line) for line in _lines(first)}
    assert "aiteam agents compose" in _context(first)
    outputs = [first, api.prompt_hook("e33-s1", project),  # the prompt reports the start line written
               api.start_hook("e33-s2", "startup", project), api.prompt_hook("e33-s2", project),
               api.start_hook("e33-s1", "resume", project), api.prompt_hook("e33-s1", project)]
    assert _times_said(outputs, CC_LINE) == 1

    key = _read_back(api, project, "e33-s1", "SessionStart:startup")
    assert _times_said([api.start_hook("e33-s3", "startup", project)], CC_LINE) == 0, "after a restart too"
    agent_compose.write_project_plan(agent_compose.plan_project(project, templates))
    api.start_hook("e33-s4", "startup", project)
    assert api.notices()[key]["status"] == "cleared"


def test_codex_says_it_once_until_the_project_is_recomposed(live):
    api, templates = live
    project = _this_repo(api, templates)
    _change_installed_template(templates)
    first = codex_hook(api, "SessionStart", "e33-c1", project)
    assert CODEX_LINE in first.get("systemMessage", ""), "Codex reads .codex/agents; trusted projects only"
    assert "aiteam agents compose" in _context(first)
    outputs = [first, codex_hook(api, "UserPromptSubmit", "e33-c1", project),
               codex_hook(api, "SessionStart", "e33-c2", project),
               codex_hook(api, "UserPromptSubmit", "e33-c2", project),
               codex_hook(api, "SessionStart", "e33-c1", project, source="resume"),
               codex_hook(api, "UserPromptSubmit", "e33-c1", project)]
    assert _times_said(outputs, CODEX_LINE) == 1

    key = _read_back(api, project, "e33-c1", "SessionStart:startup")
    agent_compose.write_project_plan(agent_compose.plan_project(project, templates))
    codex_hook(api, "SessionStart", "e33-c3", project)
    assert api.notices()[key]["status"] == "cleared"



def test_a_retired_template_is_said_with_the_fill_step_then_cleared(live):
    """Design §7.4 last row: a release retires a template the project composes.

    The line said before gives way to one that counts both agents and names the
    retired one, said once; it is read back from a new API process; done as told
    (the fill deleted, then composed), it clears.
    """
    api, templates = live
    project = _this_repo(api, templates)
    _change_installed_template(templates)
    outputs = [api.start_hook("e33-r1", "startup", project), api.prompt_hook("e33-r1", project)]
    (templates / "reviewer.md").unlink()  # the release retires reviewer; builder takes over its work
    aliases = templates.parent / "config" / "agent-template-aliases.json"
    table = json.loads(aliases.read_text(encoding="utf-8"))
    table["successors"]["reviewer"] = "builder"
    aliases.write_text(json.dumps(table), encoding="utf-8")
    retired = api.start_hook("e33-r2", "startup", project)
    assert "reviewer -> builder" in _context(retired)
    outputs += [retired, api.prompt_hook("e33-r2", project),
                api.start_hook("e33-r3", "startup", project), api.prompt_hook("e33-r3", project)]
    assert _times_said(outputs, CC_LINE) == 1 and _times_said(outputs, CC_RETIRED_LINE) == 1

    key = _read_back(api, project, "e33-r2", "SessionStart:startup")
    (project / ".claude" / "agent-slots" / "reviewer.md").unlink()
    agent_compose.write_project_plan(agent_compose.plan_project(project, templates))
    api.start_hook("e33-r4", "startup", project)
    assert api.notices()[key]["status"] == "cleared"
