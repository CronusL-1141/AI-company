"""scripts/demo_seed.py builds a demo database the Dashboard reads back as intended.

The README and product page screenshots come from this seed. It writes through the
production models, the notice ledger, the account-usage repository and the usage
ledger's own writers, so a schema or validator change breaks it here instead of on the
next screenshot round. The assertions read the data back the way the pages do (digest,
notice list, plan estimates, the overview and usage routes), across the persistence
boundary.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load_seed():
    spec = importlib.util.spec_from_file_location("demo_seed_probe", ROOT / "scripts" / "demo_seed.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


seed_module = _load_seed()
PROJECTS = {seed_module.AURORA, seed_module.MOBILE, seed_module.PIPELINE, seed_module.DOCS}


@dataclass(frozen=True)
class _Seeded:
    folder: Path  # the projects' folders, the Claude Code config folder and the Codex home
    db_path: Path

    @property
    def root(self) -> str:
        return str(self.folder / "aurora-web")


@dataclass
class _Demo:
    root: str
    db_path: Path
    db_url: str


def _host_folders(patch: pytest.MonkeyPatch, seeded: _Seeded) -> None:
    """Point the hosts' folders at the seed's, where the API looks for transcripts and the Codex state database."""
    patch.setenv("CLAUDE_CONFIG_DIR", str(seeded.folder / "claude"))
    patch.setenv("CODEX_HOME", str(seed_module.demo_session_home(seeded.root)))
    patch.delenv("CODEX_SQLITE_HOME", raising=False)


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> _Seeded:
    """One seed for the module, from the command line as a demo is built (it takes seconds);
    every test reads and changes a copy of its database."""
    # The seed reads its clock (NOW) when it is loaded, and the command line builds right after.
    # This module loaded it at collection: on a busy runner many minutes ago (15 on a GitHub
    # runner, past the 15 minutes a session counts as live), so load it again to build.
    seed_module.__spec__.loader.exec_module(seed_module)
    folder = tmp_path_factory.mktemp("demo")
    seeded = _Seeded(folder, folder / "demo.db")
    with pytest.MonkeyPatch.context() as patch:
        _host_folders(patch, seeded)
        seed_module.main(["--db", str(seeded.db_path), "--root-path", seeded.root, "--fixture"])
    return seeded


@pytest.fixture
async def demo(seeded: _Seeded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Demo]:
    """This test's copy of the seeded database, with the hosts' folders the seed wrote."""
    from aiteam.storage.connection import close_db

    _host_folders(monkeypatch, seeded)
    db_path = tmp_path / "demo.db"
    with closing(sqlite3.connect(seeded.db_path)) as source, closing(sqlite3.connect(db_path)) as copy:
        source.backup(copy)
    yield _Demo(seeded.root, db_path, f"sqlite+aiosqlite:///{db_path}")
    await close_db()


@pytest.fixture
async def api(demo: _Demo, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The API over the demo database, as the demo service runs it."""
    from aiteam.api import deps
    from aiteam.api.app import create_app
    from aiteam.api.event_bus import EventBus
    from aiteam.api.hook_translator import HookTranslator
    from aiteam.memory.store import MemoryStore
    from aiteam.orchestrator.team_manager import TeamManager
    from aiteam.storage.repository import StorageRepository

    repo = StorageRepository(db_url=demo.db_url)
    await repo.init_db()
    bus = EventBus(repo=repo)
    for name, value in (("_repository", repo), ("_event_bus", bus),
                        ("_manager", TeamManager(repository=repo, memory=MemoryStore(repository=repo))),
                        ("_hook_translator", HookTranslator(repo=repo, event_bus=bus))):
        monkeypatch.setattr(deps, name, value)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://127.0.0.1") as http:
        yield http


async def _get(api: httpx.AsyncClient, path: str, **params) -> dict:
    answer = await api.get(path, params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()


def _aware(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


async def test_seed_reads_back_as_the_pages_show_it(demo: _Demo) -> None:
    """One seed (it takes seconds) serves both the read-back and the live refresh."""
    from aiteam.api.routes.task_wall import load_task_wall_digest
    from aiteam.clock import utc_now
    from aiteam.services.codex_usage_recorder import CodexUsageRecorder
    from aiteam.storage.account_usage import AccountUsageRepository
    from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
    from aiteam.storage.repository import StorageRepository

    repo = StorageRepository(demo.db_url)
    await repo.init_db()  # The API startup migration must preserve new E10 notices.
    pid = next(project.id for project in await repo.list_projects() if project.name == seed_module.AURORA)
    digest, _ = await load_task_wall_digest(repo, pid)
    assert digest.open_total == 15
    assert digest.stale_running == 1
    assert digest.dormant_pending == 2
    assert [item.status for item in digest.stuck] == ["blocked", "failed", "running"]

    notices, _ = await repo.list_notices(statuses=None, limit=100)
    assert len(notices) == 8
    by_id: dict[str, list] = {}
    for row in notices:
        by_id.setdefault(row.catalog_id, []).append(row)
    assert set(by_id) == {
        "decisions_pending", "channel_mention", "codex_untrusted", "branch_switched",
        "blocked_secret_add", "blocked_teardown", "blocked_foreign_branch",
    }
    assert by_id["decisions_pending"][0].params["n"] == 3
    assert {row.host for row in by_id["channel_mention"]} == {"cc", "codex"}
    assert {row.status.value for row in by_id["channel_mention"]} == {"active"}
    assert by_id["codex_untrusted"][0].status.value == "snoozed"

    accounts = AccountUsageRepository(demo.db_url)
    key = (await accounts.list_accounts())[0].account_key
    recorder = CodexUsageRecorder(CodexUsageJournalRepository(demo.db_url), max_scan_seconds=30,
                                  codex_home=seed_module.demo_session_home(demo.root))
    estimates = await accounts.pricing_plan_estimates(key, now=utc_now(), recorder=recorder)
    await recorder.stop()
    assert sorted(item.window_duration_ms for item in estimates) == [
        seed_module.PLAN_5H_MS, seed_module.PLAN_WEEK_MS,
    ]
    for item, capacity in zip(sorted(estimates, key=lambda item: item.window_duration_ms),
                              (seed_module.PLAN_CAPACITY_5H_USD, seed_module.PLAN_CAPACITY_WEEK_USD)):
        assert item.status == "estimated" and item.unattributed_request_count == 0
        # The window is worth what the seed drew its whole-point percentages from.
        assert capacity <= item.estimated_total_usd < capacity * (item.used_percent + 1) / item.used_percent

    # A demo seeded a day ago: the API reset busy agents when it started, and its sessions
    # opened a day earlier than they should. --refresh-live puts both back.
    with sqlite3.connect(demo.db_path) as con:
        con.execute("UPDATE agents SET status = 'offline'")
        con.execute("UPDATE agents SET created_at = datetime(created_at, '-1 day')")
        con.execute("UPDATE teams SET created_at = datetime(created_at, '-1 day')")

    seed_module.refresh_live(demo.db_path)

    now = datetime.now(UTC)
    with closing(sqlite3.connect(demo.db_path)) as con:
        busy = set(con.execute("SELECT session_id, name FROM agents WHERE status = 'busy'"))
        busy_leaders = {sid for (sid,) in con.execute(
            "SELECT session_id FROM agents WHERE status = 'busy' AND role = 'leader'")}
        opened = dict(con.execute(
            "SELECT session_id, min(created_at) FROM agents WHERE role = 'leader' GROUP BY session_id"))
        teams = dict(con.execute(
            "SELECT json_extract(config, '$.owner_session_id'), created_at FROM teams "
            "WHERE json_extract(config, '$.kind') = 'session'"))
    assert {key for key, (status, *_rest) in seed_module.LIVE_STATE.items() if status.value == "busy"} <= busy
    # Only the sessions at work: the finished ones' leaders have the same names and stay offline.
    assert busy_leaders == set(seed_module.LIVE_SESSIONS)
    for session_id, live in seed_module.LIVE_SESSIONS.items():
        ago = now - _aware(opened[session_id])
        assert abs(ago - timedelta(minutes=live.opened_minutes)) < timedelta(minutes=5), session_id
        if session_id in teams:  # Its container team moved with it.
            assert abs(now - _aware(teams[session_id]) - ago) < timedelta(minutes=5), session_id


async def test_the_overview_shows_titled_sessions_across_projects(api: httpx.AsyncClient) -> None:
    """The rail has several projects, some at work and some not, each with its own mix of tasks,
    and every session at work has the title its host gave it and opened hours ago."""
    answer = await _get(api, "/api/overview")
    names = {row["project_id"]: row["name"] for row in answer["projects"]}
    assert set(names.values()) == PROJECTS
    assert answer["sessions_complete"] is True
    sessions = {row["session_id"]: row for row in answer["sessions"]}
    assert {sid: (names[row["project_id"]], row["title"]) for sid, row in sessions.items()} == {
        sid: (live.project, live.title) for sid, live in seed_module.LIVE_SESSIONS.items()
    }
    # The sessions' ages count from the seed's clock (``NOW``, read as the fixture built the demo),
    # not from when this test asks.
    for sid, live in seed_module.LIVE_SESSIONS.items():
        opened = seed_module.NOW - _aware(sessions[sid]["started_at"])
        assert abs(opened - timedelta(minutes=live.opened_minutes)) < timedelta(minutes=5), sid
    assert {names[row["project_id"]] for row in answer["sessions"]} == {seed_module.AURORA, seed_module.MOBILE}
    bars = [(row["completed_7d"], row["running"], row["blocked"], row["pending"]) for row in answer["projects"]]
    assert all(all(bar) for bar in bars), bars
    assert len(set(bars)) == len(bars), bars


async def test_the_usage_spreads_over_the_year_across_projects_and_models(api: httpx.AsyncClient) -> None:
    """A year of priced usage: every project has some, none is unassigned, months apart, from both hosts."""
    query = {"grain": "day", "span": 365, "group_by": "project"}
    usage = (await _get(api, "/api/usage/series", **query))["data"]
    assert {group["label"] for group in usage["groups"]} == PROJECTS
    amounts = (await _get(api, "/api/pricing/usage-series", **query))["data"]
    assert amounts["unpriced"] == [] and amounts["pending_requests"] == 0
    priced = [bucket for bucket in amounts["buckets"]
              if any(value["amount_usd"] for value in bucket["values"].values())]
    assert len({bucket["start"][:7] for bucket in priced}) >= 11
    by_project = {group["key"]: group["label"] for group in usage["groups"]}
    spent = {by_project[key] for bucket in priced for key, value in bucket["values"].items() if value["amount_usd"]}
    assert spent == PROJECTS

    models = (await _get(api, "/api/usage/series", grain="day", span=365, group_by="model", fold="false"))["data"]
    labels = {group["label"] for group in models["groups"]}
    assert {seed_module.CLAUDE_MAIN, seed_module.CLAUDE_HELPER,
            seed_module.CODEX_MAIN, seed_module.CODEX_CODE} <= labels
    for harness in ("claude-code", "codex"):
        hosted = (await _get(api, "/api/usage/series", **query, harness=harness))["data"]
        assert {group["label"] for group in hosted["groups"]} == PROJECTS, harness


def _columns(con: sqlite3.Connection) -> dict[str, tuple]:
    """The threads table's columns: name -> (type, not null, default, primary key)."""
    return {row[1]: tuple(row[2:]) for row in con.execute("PRAGMA table_info(threads)")}


def test_the_demo_prices_codex_with_rates_the_bundled_catalog_verified_last() -> None:
    """Offline, the demo prices at the bundled catalog: within the review age of its release, so no
    price review shows on the plan page (a release re-verifying other models turns this red)."""
    from aiteam.services.pricing import PRICE_VERIFICATION_MAX_AGE, bundled_catalog

    catalog = bundled_catalog()
    used = [record for record in catalog.records if record.model in (seed_module.CODEX_MAIN, seed_module.CODEX_CODE)]
    assert {record.model for record in used} == {seed_module.CODEX_MAIN, seed_module.CODEX_CODE}
    assert all(catalog.verified_at - record.verified_at < PRICE_VERIFICATION_MAX_AGE for record in used)


def test_the_codex_threads_table_declares_columns_as_codex_does() -> None:
    """The demo's titles table is a part of Codex's own, column for column, so the reader meets what it would."""
    fixture = json.loads((ROOT / "tests/fixtures/codex/state/threads.sample.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(":memory:")) as real, closing(sqlite3.connect(":memory:")) as ours:
        real.execute(fixture["schema"]["threads"])
        ours.execute(seed_module.CODEX_THREADS_TABLE)
        assert _columns(ours).items() <= _columns(real).items()


@pytest.mark.parametrize(("variable", "fixture"), [
    pytest.param("CLAUDE_CONFIG_DIR", True, id="claude-config-dir"),
    pytest.param("CODEX_SQLITE_HOME", False, id="codex-sqlite-home"),
])
def test_a_host_folder_outside_the_sandbox_is_refused_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, fixture: bool,
) -> None:
    """A run whose transcripts or Codex state database would land outside the folder of --db writes nothing."""
    sandbox, outside = tmp_path / "demo", tmp_path / "real"
    sandbox.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sandbox / "claude"))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setenv(variable, str(outside))
    with pytest.raises(SystemExit) as refused:
        seed_module.main(["--db", str(sandbox / "demo.db"), *(["--fixture"] if fixture else [])])
    assert variable in str(refused.value.code) and str(outside) in str(refused.value.code)
    assert list(sandbox.iterdir()) == [] and not outside.exists()


@pytest.mark.parametrize("how", ["data-folder", "link", "db-path", "refresh"])
def test_the_os_database_is_refused_even_with_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """--db naming the OS database, by its path, through a link or by AITEAM_DB_PATH, leaves it as it was."""
    from aiteam.paths import DB_NAME

    data, sandbox = tmp_path / "data", tmp_path / "demo"
    data.mkdir()
    sandbox.mkdir()
    database = data / DB_NAME
    database.write_bytes(b"the user's data")
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    monkeypatch.delenv("AITEAM_DB_PATH", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sandbox / "claude"))
    target = database
    if how == "link":
        target = sandbox / "demo.db"
        target.symlink_to(database)
    elif how == "db-path":
        target = sandbox / "live.db"
        target.write_bytes(b"the user's data")
        monkeypatch.setenv("AITEAM_DB_PATH", str(target))
    with pytest.raises(SystemExit) as refused:
        seed_module.main(["--db", str(target), "--refresh-live" if how == "refresh" else "--force"])
    assert "OS database" in str(refused.value.code)
    assert target.read_bytes() == database.read_bytes() == b"the user's data"


DEMO_IDENTITY = "Aurora Demo <demo@aurora.local>"


def _git_read(root: Path, *args: str) -> str:
    """Read the demo repository without any account's git configuration."""
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["git", "-C", str(root), *args], env=env, check=True, capture_output=True, text=True).stdout


def _outside(tmp_path: Path, sandbox: Path) -> set[tuple[str, int, int]]:
    """Everything under ``tmp_path`` but the sandbox: path, size and modification time."""
    return {(str(path.relative_to(tmp_path)), path.lstat().st_size, path.lstat().st_mtime_ns)
            for path in tmp_path.rglob("*") if path != sandbox and sandbox not in path.parents}


def test_the_fixture_git_keeps_to_the_sandbox_whatever_the_account_configures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account whose git would trace, run hooks and sign commits outside the demo leaves the run unchanged."""
    sandbox, account, outside = tmp_path / "demo", tmp_path / "account", tmp_path / "outside"
    for folder in (sandbox, account, outside / "hooks"):
        folder.mkdir(parents=True)
    for hook in ("post-commit", "post-checkout"):
        script = outside / "hooks" / hook
        script.write_text(f"#!/bin/sh\necho {hook} >> '{outside / 'hooks-ran'}'\n")
        script.chmod(0o755)
    (account / ".gitconfig").write_text(
        "[user]\n\tname = Real Person\n\temail = real@example.com\n"
        f"[trace2]\n\teventTarget = {outside / 'trace.json'}\n"
        f"[core]\n\thooksPath = {outside / 'hooks'}\n")
    monkeypatch.setenv("HOME", str(account))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sandbox / "claude"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(outside / "index"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Real Person")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "real@example.com")
    before = _outside(tmp_path, sandbox)

    seed_module.main(["--db", str(sandbox / "demo.db"), "--fixture"])

    assert _outside(tmp_path, sandbox) == before
    signed = _git_read(sandbox / "aurora-web-src", "log", "--format=%an <%ae>|%cn <%ce>").splitlines()
    assert signed == [f"{DEMO_IDENTITY}|{DEMO_IDENTITY}"]


def test_the_fixture_built_again_in_the_same_folder_is_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--force --fixture over an earlier fixture (here one from before sessions had titles) builds all of it."""
    sandbox = tmp_path / "demo"
    root, config = sandbox / "aurora-web-src", sandbox / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    seed_module.build_fixture(str(root))
    for transcript in config.rglob("*.jsonl"):
        kept = [line for line in transcript.read_text().splitlines(keepends=True) if '"ai-title"' not in line]
        transcript.write_text("".join(kept))

    seed_module.main(["--db", str(sandbox / "demo.db"), "--force", "--fixture"])

    titles = {entry["sessionId"]: entry["aiTitle"] for transcript in config.rglob("*.jsonl")
              for entry in map(json.loads, transcript.read_text().splitlines()) if entry["type"] == "ai-title"}
    assert titles == {sid: live.title for sid, live in seed_module.LIVE_SESSIONS.items()
                      if live.harness.value == "claude-code"}
    branches = [line for line in _git_read(root, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("branch ")]
    assert branches == ["branch refs/heads/master", "branch refs/heads/feature/auth-flow",
                        "branch refs/heads/fix/session-cache"]
