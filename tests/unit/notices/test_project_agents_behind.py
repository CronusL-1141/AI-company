"""E33 project_agents_behind: a project's composed agents lag behind the installed template sources.

docs/agent-templates-v2-design.md §7.5, docs/user-notice-design.md E33 and §17.9. The
installed template sources are a copy of this repo's plugin assets laid out as a wheel
carries them (aiteam/_shipped/, the one place compose and the detector look:
agent_template_registry.shipped, design §10.4 A). A project is composed from them out
of this repo's own fill files, for Claude and Codex.

E33 is a ``once`` entry: its unit is every session of the host (§17.2), and the key
carries the scope (host, canonical folder, the set of stale files). Delivery itself is
the shared verdict of §17; the cases below pin what E33 asks of it, one per problem the
earlier review rounds found (named in each docstring), through the real detector and
ledger. The route cases cross the persistence boundary with a new app and repository
per session.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam.clock import utc_now
from aiteam.services import agent_compose
from aiteam.services import agent_template_registry as registry
from aiteam.services.notices import delivery, ledger
from aiteam.services.notices.catalog import CATALOG
from aiteam.services.notices.detectors.project_agents import ProjectAgentsDetector

from .conftest import api_client, request, row_ids

ROOT = Path(__file__).resolve().parents[3]
CATALOG_ID = "project_agents_behind"
BEHIND = "project agent"  # every English variant; the Codex ones add the trusted-project sentence
TRUSTED = "Codex loads them only in trusted projects"
# pyproject's wheel force-include: what aiteam/_shipped/ carries.
WHEEL_ASSETS = ("agents", "agent-templates", "config/agent-template-ledger.json",
                "config/agent-template-aliases.json")


@pytest.fixture(autouse=True)
def unhurried(monkeypatch):
    # Under test load the production budgets (0.3 s detector, 1.5 s fetch) may time out,
    # which reads as "no data": the line under test would just not appear.
    monkeypatch.setattr(ProjectAgentsDetector, "timeout_s", 10.0)
    monkeypatch.setitem(ledger.DEADLINE_S, "SessionStart", 10.0)


@pytest.fixture()
def templates(tmp_path, monkeypatch) -> Path:
    """The installed template sources, as a wheel carries them; returns its agent-templates folder."""
    shipped = tmp_path / "site-packages" / "aiteam" / "_shipped"
    for relative in WHEEL_ASSETS:
        source, target = ROOT / "plugin" / relative, shipped / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copyfile(source, target)
    monkeypatch.setattr(registry, "WHEEL_ASSETS", shipped)
    assert registry.shipped().problem == ""
    return shipped / "agent-templates"


def _compose(root: Path, templates: Path) -> Path:
    """This repo's fill files composed in ``root`` for Claude and Codex."""
    if not (root / ".claude" / "agent-slots").exists():
        shutil.copytree(ROOT / ".claude" / "agent-slots", root / ".claude" / "agent-slots")
        (root / ".codex").mkdir()
    agent_compose.write_project_plan(agent_compose.plan_project(root, templates))
    return root


def _retire(templates: Path, name: str, successor: str) -> None:
    """A release retires template ``name``: its source goes, the alias table names what took over."""
    (templates / f"{name}.md").unlink()
    aliases = templates.parent / "config" / "agent-template-aliases.json"
    table = json.loads(aliases.read_text(encoding="utf-8"))
    table["successors"][name] = successor
    aliases.write_text(json.dumps(table), encoding="utf-8")


def _edit(templates: Path, name: str) -> None:
    """A newer release of one template source."""
    source = templates / f"{name}.md"
    source.write_text(source.read_text(encoding="utf-8") + "\n<!-- a newer release -->\n", encoding="utf-8")


@pytest.fixture()
def folders(tmp_path, templates) -> tuple[Path, Path]:
    """A: a composed folder whose builder is behind; B: a folder with nothing to say."""
    folder_a = _compose(tmp_path / "folder-a", templates)
    folder_b = tmp_path / "folder-b"
    folder_b.mkdir()
    _edit(templates, "builder")
    return folder_a, folder_b


async def _fetch(repo, host, session, cwd, at, *, event="SessionStart", source="startup", emitted=()):
    return await ledger.pending(
        repo, request(event=event, source=source, session=session, host=host, cwd=str(cwd), emitted=list(emitted)),
        registry=[ProjectAgentsDetector()], now=at)


async def _open_rows(repo) -> list:
    rows, _ = await repo.list_notices(statuses=("active",), catalog_ids=[CATALOG_ID])
    return rows


# ---------------------------------------------------------------------------
# The entry and its unit (§17.2, §17.9)
# ---------------------------------------------------------------------------

def test_the_entry_is_said_once_per_scope_by_each_host():
    """E33 maps to the scope unit: rows of every session and context, the key carrying the scope."""
    entry = CATALOG[CATALOG_ID]
    assert entry.dedup == "once" and entry.per_host and entry.clear == "auto"
    assert entry.hosts == frozenset({"cc", "codex"}) and entry.render_at == frozenset({"session_start"})
    ask = delivery.Ask("codex", "c1", "3:1700000000000", "SessionStart", "startup")
    unit = delivery.unit_of(entry, f"{CATALOG_ID}:codex:folder:set", ask, utc_now())
    assert unit.session_id is None and unit.context_gen is None and unit.delivered_after is None


# ---------------------------------------------------------------------------
# Through the routes, a new app and repository per session
# ---------------------------------------------------------------------------

@pytest.fixture()
async def project(tmp_path, templates, db_url) -> Path:
    """A registered project composed from the installed template sources (no E07 offer)."""
    root = _compose(tmp_path / "project", templates)
    async with api_client(db_url) as (_client, repository):
        await repository.create_project("demo", root_path=str(root))
    return root


@pytest.fixture()
def db_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path / 'api.db'}"


def _start(host: str, session: str, cwd: Path, emitted=()) -> dict:
    return {"host": host, "event": "SessionStart", "source": "startup", "session_id": session, "cwd": str(cwd),
            "facts": {"entrypoint": "cli", "fallback_language": "en", "emitted": list(emitted)}}


async def _session_start(db_url: str, host: str, session: str, cwd: Path) -> dict:
    """A session start, then the hook reports what it wrote at the first prompt."""
    async with api_client(db_url) as (client, _repository):
        answer = (await client.post("/api/notices/pending", json=_start(host, session, cwd))).json()
    if answer["delivery_ids"]:
        async with api_client(db_url) as (client, _repository):
            await client.post("/api/notices/pending", json={
                **_start(host, session, cwd, answer["delivery_ids"]), "event": "UserPromptSubmit", "source": ""})
    return answer


async def _statuses(db_url: str) -> dict[str, str]:
    async with api_client(db_url) as (client, _repository):
        listed = (await client.get("/api/notices", params={"status": "all", "limit": 100})).json()
    return {item["key"]: item["status"] for item in listed["items"] if item["catalog_id"] == CATALOG_ID}


async def test_each_host_is_told_once_about_its_own_folder_until_recomposed(db_url, project, templates):
    assert BEHIND not in (await _session_start(db_url, "cc", "s0", project))["user_text"]
    _edit(templates, "builder")
    first = await _session_start(db_url, "cc", "s1", project)
    assert "1 composed project agent is behind" in first["user_text"] and TRUSTED not in first["user_text"]
    assert "aiteam agents compose" in first["model_text"]
    assert BEHIND not in (await _session_start(db_url, "cc", "s2", project))["user_text"], "said once"
    told = await _session_start(db_url, "codex", "c1", project)
    assert "1 project agent is behind" in told["user_text"], "Codex reads .codex/agents"
    assert TRUSTED in told["user_text"] and "trusted project" in told["model_text"]
    assert BEHIND not in (await _session_start(db_url, "codex", "c2", project))["user_text"]

    _compose(project, templates)
    await _session_start(db_url, "cc", "s3", project)
    await _session_start(db_url, "codex", "c3", project)
    statuses = await _statuses(db_url)
    assert len(statuses) == 2 and set(statuses.values()) == {"cleared"}, statuses

    _edit(templates, "reviewer")  # a later release: a new set, said again
    assert "1 composed project agent is behind" in (await _session_start(db_url, "cc", "s4", project))["user_text"]


async def test_only_the_host_whose_folder_is_behind_is_told(db_url, project, templates):
    """Each host reads its own folder: one side behind says nothing to the other host's sessions.

    Each side in turn is put back to its file from before a release (the other side
    recomposed after it).
    """
    claude, codex = project / ".claude" / "agents" / "builder.md", project / ".codex" / "agents" / "builder.toml"
    before = {claude: claude.read_bytes(), codex: codex.read_bytes()}
    _edit(templates, "builder")
    _compose(project, templates)
    codex.write_bytes(before[codex])
    assert BEHIND not in (await _session_start(db_url, "cc", "s1", project))["user_text"], "Claude side current"
    assert "1 project agent is behind" in (await _session_start(db_url, "codex", "c1", project))["user_text"]

    _compose(project, templates)
    claude.write_bytes(before[claude])
    assert BEHIND not in (await _session_start(db_url, "codex", "c2", project))["user_text"], "Codex side current"
    assert "1 composed project agent is behind" in (await _session_start(db_url, "cc", "s2", project))["user_text"]


async def test_a_retired_template_is_said_with_the_steps_that_work_until_they_are_done(db_url, project, templates):
    """Design §7.4 last row: a release retires a template the project composes.

    Recomposing alone cannot be done (compose refuses the folder while a fill names the
    retired template), so the line changes: both agents are counted, the retired one
    named with what took over, and the model is told to change that fill first. It is a
    new set, said once more. Done as told (the fill deleted, then composed), it clears.
    """
    _edit(templates, "builder")
    assert "1 composed project agent is behind" in (await _session_start(db_url, "cc", "s1", project))["user_text"]
    [before] = await _statuses(db_url)

    _retire(templates, "reviewer", "builder")
    with pytest.raises(agent_compose.ComposeError, match="没有模板 `reviewer`"):
        agent_compose.plan_project(project, templates)
    told = await _session_start(db_url, "cc", "s2", project)
    assert "2 composed project agents are behind the installed templates, 1 on a retired one" in told["user_text"]
    assert "reviewer -> builder" in told["model_text"] and ".claude/agent-slots/" in told["model_text"]
    assert BEHIND not in (await _session_start(db_url, "cc", "s3", project))["user_text"], "said once"
    codex = await _session_start(db_url, "codex", "c1", project)
    assert "2 project agents are stale, 1 retired" in codex["user_text"] and TRUSTED in codex["user_text"]
    assert "reviewer -> builder" in codex["model_text"]
    statuses = await _statuses(db_url)
    assert statuses.pop(before) == "cleared" and sorted(statuses.values()) == ["active", "active"]

    (project / ".claude" / "agent-slots" / "reviewer.md").unlink()  # nothing in it is to be kept
    _compose(project, templates)
    assert not (project / ".claude" / "agents" / "reviewer.md").exists()
    assert not (project / ".codex" / "agents" / "reviewer.toml").exists()
    await _session_start(db_url, "cc", "s4", project)
    await _session_start(db_url, "codex", "c2", project)
    assert set((await _statuses(db_url)).values()) == {"cleared"}


async def test_a_template_source_gone_with_no_successor_on_record_is_no_data(db_url, project, templates):
    """No retirement this OS knows of (an incomplete install): nothing new is said, nothing cleared."""
    _edit(templates, "builder")
    await _session_start(db_url, "cc", "s1", project)
    [key] = await _statuses(db_url)
    (templates / "reviewer.md").unlink()  # the alias table still has reviewer taking over its own work
    assert BEHIND not in (await _session_start(db_url, "cc", "s2", project))["user_text"]
    assert await _statuses(db_url) == {key: "active"}


async def test_hand_written_agents_say_nothing(db_url, project):
    (project / ".claude" / "agents" / "mine.md").write_text("---\nname: mine\n---\nmine\n", encoding="utf-8")
    assert BEHIND not in (await _session_start(db_url, "cc", "s1", project))["user_text"]
    assert await _statuses(db_url) == {}


async def test_without_installed_template_sources_nothing_is_cleared(db_url, project, templates, monkeypatch):
    """Missing evidence (no template sources found) keeps an open notice open."""
    _edit(templates, "builder")
    async with api_client(db_url) as (client, _repository):  # found, never reported written
        answer = (await client.post("/api/notices/pending", json=_start("cc", "s1", project))).json()
    assert BEHIND in answer["user_text"]
    monkeypatch.setattr(registry, "shipped", lambda: registry.Shipped(None, "no assets"))
    await _session_start(db_url, "cc", "s2", project)
    assert set((await _statuses(db_url)).values()) == {"active"}


async def test_the_folder_shows_in_the_list_route_and_notice_list(db_url, project, templates, monkeypatch):
    """Review 7: a folder-scoped notice (E33, like E07) says which folder it is about."""
    from aiteam.mcp.tools import notices as notice_tools

    _edit(templates, "builder")
    await _session_start(db_url, "cc", "s1", project)
    async with api_client(db_url) as (client, _repository):
        listed = (await client.get("/api/notices", params={"status": "all", "limit": 100})).json()
        [item] = [row for row in listed["items"] if row["catalog_id"] == CATALOG_ID]
        detail = (await client.get(f"/api/notices/{item['key']}")).json()
    assert item["folder"] == str(project.resolve()) == detail["folder"]

    tools = {}

    class _Collector:
        def tool(self, *args, **kwargs):
            def decorate(fn):
                tools[fn.__name__] = fn
                return fn
            return decorate

    notice_tools.register(_Collector())
    monkeypatch.setattr(notice_tools, "_api_call", lambda *args, **kwargs: listed)
    [row] = [row for row in tools["notice_list"](status="all")["items"] if row["key"] == item["key"]]
    assert row["folder"] == str(project.resolve())


# ---------------------------------------------------------------------------
# Detection: what is evidence, what is not
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="permission bits are not enforced")
async def test_an_unreadable_template_source_clears_nothing(repo, folders, templates):
    """Review 6: one template source that cannot be read is no data, not a recovery."""
    folder_a, _ = folders
    now = utc_now()
    await _fetch(repo, "cc", "a1", folder_a, now)
    assert len(await _open_rows(repo)) == 1
    _compose(folder_a, templates)  # recomposed...
    source = templates / "reviewer.md"
    os.chmod(source, 0)  # ...but one template source cannot be read now
    try:
        await _fetch(repo, "cc", "a2", folder_a, now + timedelta(seconds=1))
    finally:
        os.chmod(source, 0o644)
    assert len(await _open_rows(repo)) == 1
    await _fetch(repo, "cc", "a3", folder_a, now + timedelta(seconds=2))
    assert await _open_rows(repo) == []


async def test_composed_agents_at_or_under_a_link_are_not_reported(repo, folders, templates, tmp_path):
    """Design §10.4 B: compose never writes at a link, so telling the user to recompose there helps nobody."""
    folder_a, _ = folders
    _edit(templates, "reviewer")
    agents = folder_a / ".claude" / "agents"
    kept = tmp_path / "kept" / "builder.md"
    kept.parent.mkdir()
    shutil.move(agents / "builder.md", kept)
    (agents / "builder.md").symlink_to(kept)
    now = utc_now()
    shown = await _fetch(repo, "cc", "a1", folder_a, now)
    assert "1 composed project agent is behind" in shown.user_text, "the reviewer only: the builder is a link"

    elsewhere = tmp_path / "kept" / "agents"
    shutil.move(agents, elsewhere)
    agents.symlink_to(elsewhere, target_is_directory=True)
    await _fetch(repo, "cc", "a2", folder_a, now + timedelta(seconds=1))
    assert await _open_rows(repo) == [], "the whole folder is the user's link"


# ---------------------------------------------------------------------------
# Scope: one canonical folder for the key, clearing and delivery
# ---------------------------------------------------------------------------

async def test_a_start_without_a_session_id_is_never_heard_in_another_folder(repo, folders):
    """Review 6: a start in A with no session id once let a session in B hear of A."""
    folder_a, folder_b = folders
    now = utc_now()
    await _fetch(repo, "cc", "", folder_a, now)
    assert BEHIND not in (await _fetch(repo, "cc", "b1", folder_b, now + timedelta(seconds=1))).user_text
    assert BEHIND in (await _fetch(repo, "cc", "a1", folder_a, now + timedelta(seconds=2))).user_text


async def test_a_session_resumed_in_another_folder_is_not_given_it_again(repo, folders):
    """Review 6: given in A and never written, the same session resumed in B 61 s later once got it."""
    folder_a, folder_b = folders
    now = utc_now()
    assert BEHIND in (await _fetch(repo, "codex", "c1", folder_a, now)).user_text
    resumed = await _fetch(repo, "codex", "c1", folder_b, now + timedelta(seconds=61), source="resume")
    assert BEHIND not in resumed.user_text


async def test_an_unconfirmed_show_does_not_use_up_the_once(repo, folders):
    """Review 7: a line written on an unreliable exit, never shown for sure, held the folder for good.

    c1 got it on a resume in A and went on in B (not given again there). Only a
    delivery fills the unit (§17.2): after the minute in flight the next session in A
    hears it, and its startup line, a reliable exit, is the once.
    """
    folder_a, folder_b = folders
    now = utc_now()

    def at(seconds):
        return now + timedelta(seconds=seconds)

    shown = await _fetch(repo, "codex", "c1", folder_a, at(0), source="resume")
    assert BEHIND in shown.user_text
    elsewhere = await _fetch(repo, "codex", "c1", folder_b, at(1), event="UserPromptSubmit",
                             emitted=shown.delivery_ids)
    assert BEHIND not in elsewhere.user_text, "not given again in another folder"
    assert BEHIND not in (await _fetch(repo, "codex", "c2", folder_a, at(2))).user_text, "c1's giving in flight"
    fresh = await _fetch(repo, "codex", "c3", folder_a, at(61))
    assert BEHIND in fresh.user_text, "written but not delivered: the once is not used up"
    await _fetch(repo, "codex", "c3", folder_a, at(62), event="UserPromptSubmit", emitted=fresh.delivery_ids)
    assert BEHIND not in (await _fetch(repo, "codex", "c4", folder_a, at(63))).user_text, "delivered: the once"


# ---------------------------------------------------------------------------
# Once: in flight, delivered, given again, not bound to a session
# ---------------------------------------------------------------------------

async def test_after_a_delivery_an_old_session_is_not_given_it_again(repo, folders):
    """Review 8: c0 got it on a resume and left; c1 had it delivered; c0 came back and was told again."""
    folder_a, _ = folders
    now = utc_now()
    first = await _fetch(repo, "codex", "c0", folder_a, now, source="resume")
    assert first.delivery_ids
    second = await _fetch(repo, "codex", "c1", folder_a, now + timedelta(seconds=61), emitted=first.delivery_ids)
    assert second.delivery_ids, "c0's line was written, not delivered, and no longer in flight"
    await _fetch(repo, "codex", "c1", folder_a, now + timedelta(seconds=62), event="UserPromptSubmit",
                 emitted=second.delivery_ids)
    back = await _fetch(repo, "codex", "c0", folder_a, now + timedelta(seconds=63), event="UserPromptSubmit")
    assert back.delivery_ids == [] and back.user_text == ""


async def test_sessions_resumed_within_a_minute_are_told_once(repo, folders):
    """Review 8: five resumed sessions within five seconds were each told."""
    folder_a, _ = folders
    now = utc_now()
    told, previous = [], []
    for index in range(5):
        answer = await _fetch(repo, "codex", f"c{index}", folder_a, now + timedelta(seconds=index),
                              source="resume", emitted=previous)
        told.append(BEHIND in answer.user_text)
        previous = answer.delivery_ids or previous
    assert told == [True, False, False, False, False]


async def test_giving_it_again_holds_the_other_sessions_off_for_a_minute(repo, folders):
    """Review 9: a line given again at a prompt did not hold the scope, so a second session was told too."""
    folder_a, _ = folders
    now = utc_now()
    first = await _fetch(repo, "codex", "c0", folder_a, now, source="resume")
    assert BEHIND not in (await _fetch(repo, "codex", "c9", folder_a, now + timedelta(seconds=1),
                                       emitted=first.delivery_ids)).user_text, "c0's giving in flight"
    again = await _fetch(repo, "codex", "c0", folder_a, now + timedelta(seconds=70), event="UserPromptSubmit")
    assert row_ids(again.delivery_ids) == row_ids(first.delivery_ids), "Codex cannot check: action level, again"
    assert BEHIND not in (await _fetch(repo, "codex", "c1", folder_a, now + timedelta(seconds=75))).user_text


async def test_a_later_session_does_not_take_the_line_from_the_one_it_was_given_to(repo, folders):
    """Review 11: a hit was bound to the session that last found it, so a later start took the line away.

    s1's start output was lost (no receipt); s2 started meanwhile and found the same
    set. The notice belongs to the folder, not to a session (§17.9): s1 gets its line
    again at its next fetch after the minute in flight (§17.4 D), and once that is
    delivered nobody hears it again.
    """
    folder_a, _ = folders
    now = utc_now()
    first = await _fetch(repo, "cc", "s1", folder_a, now)
    assert BEHIND in first.user_text
    assert BEHIND not in (await _fetch(repo, "cc", "s2", folder_a, now + timedelta(seconds=5))).user_text
    again = await _fetch(repo, "cc", "s1", folder_a, now + timedelta(seconds=61), event="UserPromptSubmit")
    assert row_ids(again.delivery_ids) == row_ids(first.delivery_ids)
    await _fetch(repo, "cc", "s1", folder_a, now + timedelta(seconds=62), event="UserPromptSubmit",
                 emitted=again.delivery_ids)
    for session, seconds in (("s2", 63), ("s3", 64)):
        assert BEHIND not in (await _fetch(repo, "cc", session, folder_a, now + timedelta(seconds=seconds))).user_text
    [row] = await _open_rows(repo)
    assert row.session_id == ""
