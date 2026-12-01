"""Conversation-authorised config writes (docs/user-notice-design.md §5.9) and the notice tools."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.hooks import hook_versions
from aiteam.services import config_change
from aiteam.services.config_change import ConfigChangeError
from aiteam.services.notices import ledger
from aiteam.services.notices.detectors import installed_copies as copies
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import EventType

from .test_installed_copies import CHAIN, install_copies, make_source_tree, rebuild, release_of

CONFIG_WRITE = EventType.DECISION_USER_CONFIG_WRITE.value
OLD_DOCTOR = "doctor v1\n"  # an older version the asset ledger lists: the OS's, offered for refreshing


@pytest.fixture()
def stale_install(isolated_home, tmp_path, monkeypatch):
    """A source install behind its checkout: the hook chain runs an older version, one command is older."""
    root = make_source_tree(tmp_path / "checkout")
    monkeypatch.setattr(copies, "_api_source_root", lambda: root)
    copies._cache.clear()
    config = install_copies(isolated_home, root)
    rebuild(root, "send_event.py")
    (config / "commands" / "os-doctor.md").write_text(OLD_DOCTOR, encoding="utf-8")
    return root, config


def _md5(path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _running(config) -> str | None:
    """The version the config folder's hook chain runs (CURRENT)."""
    return hook_versions.read_current(config, config / CHAIN)[0]


def _snapshot(folder) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(folder.rglob("*")) if path.is_file() and not path.is_symlink()}


def test_preview_lists_every_file_and_apply_writes_with_backups(stale_install):
    root, config = stale_install
    old, new = _running(config), release_of(root).name
    shown = config_change.preview("sync_installed_copies", now=1000)
    assert shown["baseline"] == {"root": str(root), "branch": "master", "version": "9.9.9"}
    assert shown["warnings"] == [] and shown["confirm_token"].startswith("1000.")
    actions = {target["path"].split("/.claude/", 1)[1]: target["action"] for target in shown["targets"]}
    assert actions == {"commands/os-doctor.md": "write", f"{CHAIN}/CURRENT": "write"}
    assert f"switch the hook chain {old} -> {new}" in shown["summary"].lower()
    assert "restart" in shown["summary"] and "no other file is deleted" in shown["summary"]

    data = config_change.apply("sync_installed_copies", shown["confirm_token"], "好，同步吧", now=1100)
    chain = config / CHAIN
    assert _running(config) == new and hook_versions.current(config, chain).whole
    assert _md5(chain / "versions" / new / "send_event.py") == _md5(root / "plugin" / "hooks" / "send_event.py")
    assert (chain / "send_event.py").read_bytes() == hook_versions.stub_bytes()
    assert hook_versions.owner_record(config, chain)["previous"] == old, "the previous version is the way back"
    assert (chain / "versions" / old).is_dir()
    switched = next(item for item in data["targets"] if item["path"].endswith("/CURRENT"))
    assert switched["backup"] == "" and switched["before_sha256"] == hashlib.sha256(f"{old}\n".encode()).hexdigest()
    backup = config / "commands" / ("os-doctor.md" + data["backup_suffix"])
    assert backup.read_text(encoding="utf-8") == OLD_DOCTOR
    assert _md5(config / "commands" / "os-doctor.md") == _md5(root / "plugin" / "commands" / "os-doctor.md")
    assert data["user_quote"] == "好，同步吧" and data["notice_key"].startswith("installed_copy_stale:cc:")
    diff = copies.compare_sync()
    assert diff.stale == () and diff.chain is None
    assert (config / "skills" / "mine" / "SKILL.md").exists()  # nothing outside the plan touched


def test_apply_refuses_when_files_changed_after_the_preview(stale_install):
    root, config = stale_install
    running = _running(config)
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    target = config / "commands" / "os-doctor.md"
    target.write_text("edited meanwhile\n", encoding="utf-8")
    with pytest.raises(ConfigChangeError, match="changed since the preview"):
        config_change.apply("sync_installed_copies", token, "yes", now=1010)
    assert target.read_text(encoding="utf-8") == "edited meanwhile\n"
    assert _running(config) == running
    # The checkout moving on after the preview changes the version the chain would switch to.
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    rebuild(root, "user_notice.py")
    with pytest.raises(ConfigChangeError, match="changed since the preview"):
        config_change.apply("sync_installed_copies", token, "yes", now=1010)
    assert _running(config) == running


@pytest.mark.parametrize(("quote", "delay", "match"), [
    ("", 10, "user_quote is required"),
    ("   ", 10, "user_quote is required"),
    ("yes", 601, "expired"),
    ("yes", -5, "expired"),
], ids=["empty-quote", "blank-quote", "expired", "future"])
def test_apply_needs_the_quote_and_a_fresh_token(stale_install, quote, delay, match):
    _root, config = stale_install
    before = _snapshot(config)
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    with pytest.raises(ConfigChangeError, match=match):
        config_change.apply("sync_installed_copies", token, quote, now=1000 + delay)
    assert _snapshot(config) == before


def test_token_from_another_process_or_forged_is_refused(stale_install, monkeypatch):
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    monkeypatch.setattr(config_change, "_KEY", b"another process" * 2)
    with pytest.raises(ConfigChangeError, match="changed since the preview"):
        config_change.apply("sync_installed_copies", token, "yes", now=1010)
    with pytest.raises(ConfigChangeError, match="malformed"):
        config_change.apply("sync_installed_copies", "abc", "yes", now=1010)


def test_non_master_baseline_warns(stale_install):
    root, _config = stale_install
    (root / ".git" / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    shown = config_change.preview("sync_installed_copies")
    assert shown["baseline"]["branch"] == "feature" and "not master" in shown["warnings"][0]


def test_nothing_to_do_has_no_token(isolated_home, tmp_path, monkeypatch):
    root = make_source_tree(tmp_path / "checkout")
    monkeypatch.setattr(copies, "_api_source_root", lambda: root)
    copies._cache.clear()
    install_copies(isolated_home, root)
    shown = config_change.preview("sync_installed_copies")
    assert shown["nothing_to_do"] and shown["confirm_token"] == ""


def test_plugin_install_and_unknown_changes_are_refused(isolated_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / ".codex"))
    before = sorted(path.relative_to(isolated_home).as_posix() for path in isolated_home.rglob("*"))
    with pytest.raises(ConfigChangeError, match="No source install"):
        config_change.preview("sync_installed_copies")
    with pytest.raises(ConfigChangeError, match="No valid Codex install receipt"):
        config_change.preview("update_codex_adapter")
    with pytest.raises(ConfigChangeError, match="Unknown change"):
        config_change.preview("rm_rf")
    assert sorted(path.relative_to(isolated_home).as_posix() for path in isolated_home.rglob("*")) == before


def test_compact_local_record_fits_one_line():
    data = {"change": "sync_installed_copies", "user_quote": "好" * 900,
            "targets": [{"path": f"/x/{index}", "before_sha256": "a" * 64} for index in range(40)],
            "baseline": {"root": "/r"}}
    slim = config_change.compact_for_local_record(data)
    assert slim["target_count"] == 40 and len(slim["targets_sha256"]) == 64
    assert len(json.dumps(slim, ensure_ascii=False).encode("utf-8")) < 1024


# ---------------------------------------------------------------------------
# Recording the decision event: API endpoint and local fallback, one event per uuid
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _client(db_url: str):
    repository = StorageRepository(db_url=db_url)
    await repository.init_db()
    deps._repository = repository
    deps._event_bus = EventBus(repo=repository)
    app = create_app()

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, repository
    finally:
        deps._repository = None
        deps._event_bus = None


async def _config_events(db_url):
    await close_db()
    fresh = StorageRepository(db_url=db_url)
    return await fresh.list_events(event_type=CONFIG_WRITE, limit=50)


async def test_consent_endpoint_is_idempotent_across_the_api_and_the_local_file(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'c.db'}"
    record = {"uuid": "abcdef0123456789", "kind": "consent", "at": "2026-09-24T01:00:00Z",
              "change": "sync_installed_copies", "user_quote": "同步", "host": "cc",
              "targets": [{"path": "/x", "action": "write"}]}
    async with _client(db_url) as (client, _repo):
        assert (await client.post("/api/notices/consent", json=record)).json()["success"]
        assert (await client.post("/api/notices/consent", json=record)).status_code == 200
        bad = await client.post("/api/notices/consent", json={**record, "kind": "local_notice"})
        assert bad.status_code == 400
        smuggled = {**record, "uuid": "fedcba9876543210", "anything": "x" * 1000}
        assert (await client.post("/api/notices/consent", json=smuggled)).status_code == 200
    events = await _config_events(db_url)
    assert len(events) == 2 and all("anything" not in event.data for event in events)
    events = [event for event in events if event.data.get("user_quote") == "同步"]
    assert events[0].data["targets"] == [{"path": "/x", "action": "write"}]
    # The same record arriving later from a hook's local file lands on the same event.
    repo = StorageRepository(db_url=db_url)
    await ledger.import_local_records(repo, "cc", [record], events[0].timestamp)
    assert len(await _config_events(db_url)) == 2
    await close_db()


def _tools(module):
    collected = {}

    class _Collector:
        def tool(self, *args, **kwargs):
            def decorate(fn):
                collected[fn.__name__] = fn
                return fn
            return decorate

    module.register(_Collector())
    return collected


async def test_os_config_change_falls_back_to_the_local_record_when_the_api_is_down(stale_install, monkeypatch):
    from aiteam.mcp.tools import infra

    calls = []

    def api_down(method, path, body=None, **_kwargs):
        calls.append((method, path))
        return {"success": False, "error": "unreachable"}

    monkeypatch.setattr(infra, "_api_call", api_down)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    tool = _tools(infra)["os_config_change"]
    shown = await tool("sync_installed_copies")
    assert shown["mode"] == "preview" and ("POST", "/api/notices/consent") not in calls
    refused = await tool("sync_installed_copies", shown["confirm_token"], "")
    assert refused["success"] is False and "user_quote" in refused["error"]
    applied = await tool("sync_installed_copies", shown["confirm_token"], "同步 OS 装机面，确认")
    assert applied["success"] and applied["event"]["recorded"] == "local"
    assert ("POST", "/api/notices/consent") in calls
    lines = infra._local_record_path("cc").read_text(encoding="utf-8").splitlines()
    [record] = [json.loads(line) for line in lines]
    assert record["kind"] == "consent" and record["session_id"] == "sess-1"
    assert record["tool"] == "os_config_change" and record["user_quote"] == "同步 OS 装机面，确认"
    assert all(len(line.encode("utf-8")) <= 1024 for line in lines)


async def test_local_consent_record_becomes_one_event(stale_install, monkeypatch, repo):
    from aiteam.mcp.tools import infra

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cc-consent-import-test")
    monkeypatch.setattr(infra, "_api_call", lambda *a, **k: {"success": False})
    tool = _tools(infra)["os_config_change"]
    shown = await tool("sync_installed_copies")
    await tool("sync_installed_copies", shown["confirm_token"], "yes")
    [record] = [json.loads(line) for line in infra._local_record_path("cc").read_text().splitlines()]
    await ledger.import_local_records(repo, "cc", [record], ledger.utc_now())
    await ledger.import_local_records(repo, "cc", [record], ledger.utc_now())
    events = await repo.list_events(event_type=CONFIG_WRITE)
    assert len(events) == 1 and events[0].data["change"] == "sync_installed_copies"


def test_notice_tools_are_layered(monkeypatch):
    from aiteam.mcp.tools import notices

    seen = []

    def fake(method, path, body=None, **_kwargs):
        seen.append((method, path))
        if path.startswith("/api/notices?"):
            return {"items": [{"key": "k", "user_line": "l", "action": "a",
                               "last_delivery": {"event": "UserPromptSubmit", "emitted_at": "2026-09-24T01:00:00Z"},
                               "kind": "action", "status": "active"}], "total": 7, "language": "zh"}
        return {"success": True}

    monkeypatch.setattr(notices, "_api_call", fake)
    tools = _tools(notices)
    listed = tools["notice_list"](limit=500)
    assert listed["total"] == 7 and listed["limit"] == 100 and "last_delivery" not in listed["items"][0]
    assert listed["items"][0]["last_shown"] == "UserPromptSubmit 2026-09-24T01:00:00Z"
    assert seen[-1] == ("GET", "/api/notices?status=active&limit=100&fresh=1")
    assert tools["notice_list"](status="bogus")["success"] is False
    tools["notice_list"](key="unregistered_dir:/a/b")
    assert seen[-1] == ("GET", "/api/notices/unregistered_dir:%2Fa%2Fb")
    tools["notice_dismiss"]("k:1", hours=24)
    assert seen[-1] == ("POST", "/api/notices/k:1/snooze?hours=24.0")
    tools["notice_dismiss"]("k:1")
    assert seen[-1] == ("POST", "/api/notices/k:1/dismiss")


def test_apply_plan_executor_owns_the_write_set(monkeypatch):
    """The Codex batch hands the whole write to its adapter; token and quote stay here."""
    state = {"sha": "a" * 64}
    calls = []

    def plan():
        return config_change.Plan(
            change="fake_adapter",
            targets=(config_change.Target("/x/hook.py", "write", state["sha"], "b" * 64, "replace hook.py"),),
            baseline={"root": "/repo", "branch": "master"},
            payload={"schema": 1, "baseline": {"state_sha256": state["sha"]}},
        )

    def apply_plan(current):
        calls.append(current.payload)
        return {"targets": [{"path": "/x/hook.py", "action": "write", "backup": "/x/hook.py.bak"}]}

    monkeypatch.setitem(config_change.CHANGES, "fake_adapter", config_change.ChangeSpec(
        name="fake_adapter", description="test", plan=plan, apply_plan=apply_plan,
    ))
    token = config_change.preview("fake_adapter", now=1000)["confirm_token"]
    state["sha"] = "c" * 64  # the adapter's state drifted after the preview
    with pytest.raises(ConfigChangeError, match="changed since the preview"):
        config_change.apply("fake_adapter", token, "yes", now=1010)
    assert calls == []
    token = config_change.preview("fake_adapter", now=1000)["confirm_token"]
    data = config_change.apply("fake_adapter", token, "更新 Codex 适配器", now=1010)
    assert calls == [{"schema": 1, "baseline": {"state_sha256": "c" * 64}}]
    assert data["targets"][0]["backup"] == "/x/hook.py.bak" and data["user_quote"] == "更新 Codex 适配器"
    assert data["change"] == "fake_adapter" and data["baseline"]["branch"] == "master"


def test_register_change_fills_the_reserved_slot(monkeypatch):
    monkeypatch.setattr(config_change, "CHANGES", dict(config_change.CHANGES))
    monkeypatch.setattr(config_change, "RESERVED", dict(config_change.RESERVED))
    spec = config_change.ChangeSpec(name="update_codex_adapter", description="d",
                                    plan=lambda: config_change.Plan(change="update_codex_adapter", targets=()),
                                    apply_plan=lambda plan: {"targets": []})
    config_change.register_change(spec)
    assert "update_codex_adapter" not in config_change.RESERVED
    assert config_change.preview("update_codex_adapter")["nothing_to_do"]


def _fail_on_second_write(monkeypatch):
    real = config_change.CHANGES["sync_installed_copies"]
    count = {"n": 0}

    def write(target):
        count["n"] += 1
        if count["n"] == 2:
            raise OSError("disk full")
        real.write(target)

    monkeypatch.setitem(config_change.CHANGES, "sync_installed_copies",
                        config_change.ChangeSpec(real.name, real.description, real.plan, write=write))


def test_a_failed_write_reports_what_was_already_done(stale_install, monkeypatch):
    _fail_on_second_write(monkeypatch)
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    with pytest.raises(ConfigChangeError, match="disk full") as caught:
        config_change.apply("sync_installed_copies", token, "yes", now=1010)
    partial = caught.value.partial
    assert partial["status"] == "partial" and len(partial["targets"]) == 1
    assert partial["user_quote"] == "yes" and "disk full" in partial["error"]
    done = partial["targets"][0]  # the chain switch went through; CURRENT is never backed up
    assert done["path"].endswith("/CURRENT") and Path(done["path"]).exists() and done["backup"] == ""
    failed = partial["failed_target"]  # the command was backed up and then not written
    assert failed["action"] == "write" and failed["path"].endswith("os-doctor.md")
    assert Path(failed["backup"]).read_text(encoding="utf-8") == OLD_DOCTOR
    assert Path(failed["path"]).read_text(encoding="utf-8") == OLD_DOCTOR


async def test_os_config_change_records_a_partial_write_and_the_codex_host(stale_install, monkeypatch):
    from aiteam.mcp.tools import infra

    monkeypatch.setattr(infra, "_api_call", lambda *a, **k: {"success": False})
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    _fail_on_second_write(monkeypatch)
    tool = _tools(infra)["os_config_change"]
    shown = await tool("sync_installed_copies")
    result = await tool("sync_installed_copies", shown["confirm_token"], "yes")
    assert result["success"] is False and result["status"] == "partial" and len(result["targets"]) == 1
    assert result["event"]["recorded"] == "local"
    [record] = [json.loads(line) for line in infra._local_record_path("codex").read_text().splitlines()]
    assert record["status"] == "partial" and record["host"] == "codex" and record["target_count"] == 1
    assert record["failed_path"].endswith("os-doctor.md")


def test_preview_flags_copies_edited_on_this_machine(stale_install):
    import os

    root, config = stale_install
    edited = config / "commands" / "os-doctor.md"
    source = root / "plugin" / "commands" / "os-doctor.md"
    stat = source.stat()
    os.utime(source, (stat.st_atime, stat.st_mtime - 3600))  # the user's copy is newer
    shown = config_change.preview("sync_installed_copies")
    assert "modified on this machine" in shown["warnings"][0] and "commands/os-doctor.md" in shown["warnings"][0]
    summaries = {target["path"].rsplit("/", 1)[1]: target["summary"] for target in shown["targets"]}
    assert summaries["os-doctor.md"].startswith("replace locally modified")
    os.utime(edited, (stat.st_atime, stat.st_mtime - 7200))  # now the source is newer: plain lag
    shown = config_change.preview("sync_installed_copies")
    assert not any("modified on this machine" in warning for warning in shown["warnings"])



async def test_os_config_change_never_blocks_the_event_loop(stale_install, monkeypatch):
    """Planning may run git (the Codex adapter); the MCP server keeps serving meanwhile."""
    import asyncio
    import time

    from aiteam.mcp.tools import infra

    monkeypatch.setattr(infra, "_api_call", lambda *a, **k: {"success": False})
    real = config_change.CHANGES["sync_installed_copies"]

    def slow_plan():
        time.sleep(0.4)  # a blocking subprocess, as the adapter's preview does
        return real.plan()

    def slow_write(target):
        time.sleep(0.2)
        real.write(target)

    monkeypatch.setitem(config_change.CHANGES, "sync_installed_copies",
                        config_change.ChangeSpec(real.name, real.description, slow_plan, write=slow_write))
    tool = _tools(infra)["os_config_change"]
    beats = 0
    stop = False

    async def heartbeat():
        nonlocal beats
        while not stop:
            beats += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(heartbeat())
    try:
        shown = await tool("sync_installed_copies")
        during_preview = beats
        applied = await tool("sync_installed_copies", shown["confirm_token"], "yes")
    finally:
        stop = True
        await task
    assert applied["success"]
    # A blocked loop would leave the heartbeat at 0-1 beats across 0.4s of planning.
    assert during_preview > 50 and beats > during_preview + 50


# Owner of this config folder's chain, not the machine-wide install_path.txt
# (docs/config-dir-compat-design.md §4.3).

def _own(config, installed_by: str | None) -> None:
    if installed_by is None:
        (config / CHAIN / ".chain-owner.json").unlink(missing_ok=True)
    else:
        hook_versions.write_owner(config, config / CHAIN, {"installed_by": installed_by, "baseline": "/x",
                                                           "version": "1"})


def test_a_source_owner_record_is_enough_to_sync(stale_install, isolated_home):
    _root, config = stale_install
    (isolated_home / ".aiteam" / "install_path.txt").unlink()
    _own(config, "source")
    shown = config_change.preview("sync_installed_copies")
    assert shown["confirm_token"] and len(shown["targets"]) == 2


def test_a_plugin_owned_chain_is_never_overwritten_from_a_source_tree(stale_install):
    """A source install elsewhere on the machine (install_path.txt) does not own this folder's chain."""
    _root, config = stale_install
    _own(config, "plugin")
    before = _snapshot(config)
    with pytest.raises(ConfigChangeError, match="No source install"):
        config_change.preview("sync_installed_copies")
    assert _snapshot(config) == before


@pytest.mark.parametrize("install_path", [True, False])
def test_without_an_owner_record_install_path_still_decides(stale_install, isolated_home, install_path):
    _root, config = stale_install
    _own(config, None)
    if not install_path:
        (isolated_home / ".aiteam" / "install_path.txt").unlink()
        with pytest.raises(ConfigChangeError, match="No source install"):
            config_change.preview("sync_installed_copies")
    else:
        assert config_change.preview("sync_installed_copies")["confirm_token"]


def test_a_folder_bound_for_a_request_never_receives_copies(stale_install, tmp_path):
    """In the API a request may name a config folder (for reading); the copies go to the own one."""
    from aiteam.paths import bind_cc_config_dir, unbind_cc_config_dir

    _root, config = stale_install
    victim = tmp_path / "victim"
    (victim / "hooks" / "ai-team-os").mkdir(parents=True)
    token = bind_cc_config_dir(victim)
    try:
        shown = config_change.preview("sync_installed_copies")
    finally:
        unbind_cc_config_dir(token)
    assert shown["targets"] and all(str(config) in target["path"] for target in shown["targets"])
    assert not any(str(victim) in target["path"] for target in shown["targets"])


# ---------------------------------------------------------------------------
# Links are the user's arrangement: E11 never offers or replaces one (task 0daeae48)
# ---------------------------------------------------------------------------


def _stale_agent_template(root, config):
    """team-member.md installed as an older version the template ledger lists: E11 offers to refresh it."""
    ledger_path = root / "plugin" / "config" / "agent-template-ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    versions = sorted(hashlib.sha256(text).hexdigest() for text in (b"member v1\n", b"member v2\n"))
    ledger_path.write_text(json.dumps({"active": {"team-member.md": versions}, "retired": {}}), encoding="utf-8")
    copy = config / "agents" / "team-member.md"
    copy.write_text("member v1\n", encoding="utf-8")
    return copy


async def test_a_template_moved_away_and_linked_back_voids_the_token(stale_install, tmp_path, monkeypatch):
    """The move keeps size and mtime, so only the link's own identity can tell the preview is out of date."""
    import os

    from aiteam.mcp.tools import infra

    root, config = stale_install
    copy = _stale_agent_template(root, config)
    monkeypatch.setattr(infra, "_api_call", lambda *a, **k: {"success": False})
    tool = _tools(infra)["os_config_change"]
    shown = await tool("sync_installed_copies")
    assert str(copy) in [target["path"] for target in shown["targets"]]

    kept = tmp_path / "dotfiles" / "team-member.md"
    kept.parent.mkdir()
    os.rename(copy, kept)
    copy.symlink_to(kept)
    applied = await tool("sync_installed_copies", shown["confirm_token"], "同步 OS 装机面")
    assert applied["success"] is False and "preview" in applied["error"]
    assert copy.is_symlink() and copy.resolve() == kept.resolve()
    assert kept.read_text(encoding="utf-8") == "member v1\n"
    assert str(copy) not in [target["path"] for target in (await tool("sync_installed_copies"))["targets"]]


def _chain_current(config, root) -> None:
    """Bring the chain to the checkout's version (what a sync would do), leaving the rest as it is."""
    hook_versions.apply(hook_versions.plan(config, config / CHAIN, release_of(root), installed_by="source"))
    copies._cache.clear()


def _link_to_mine(installed, tmp_path) -> None:
    mine = tmp_path / "mine" / installed.name
    mine.parent.mkdir(exist_ok=True)
    mine.write_text("the user's own version\n", encoding="utf-8")
    installed.unlink(missing_ok=True)
    installed.symlink_to(mine)


def test_a_linked_copy_of_any_kind_is_never_offered(stale_install, tmp_path):
    root, config = stale_install
    _chain_current(config, root)
    _link_to_mine(config / "commands" / "os-doctor.md", tmp_path)
    (config / "skills" / "os-release" / "SKILL.md").unlink()
    (config / "skills" / "os-release" / "SKILL.md").symlink_to(tmp_path / "gone.md")  # dangling
    shown = config_change.preview("sync_installed_copies")
    assert shown["nothing_to_do"] and shown["targets"] == []
    assert {item["path"] for item in shown["skipped"]} == {
        str(config / "commands" / "os-doctor.md"), str(config / "skills" / "os-release" / "SKILL.md")}


def test_an_entry_stub_the_user_linked_is_named_not_offered(stale_install, tmp_path):
    """The user's link at an entry name runs instead of the OS hook (design §3.7, linked): named, not offered."""
    root, config = stale_install
    _chain_current(config, root)
    (config / "commands" / "os-doctor.md").write_bytes((root / "plugin" / "commands" / "os-doctor.md").read_bytes())
    _link_to_mine(config / CHAIN / "send_event.py", tmp_path)
    (config / CHAIN / "workflow_reminder.py").unlink()
    (config / CHAIN / "workflow_reminder.py").symlink_to(tmp_path / "gone.py")  # dangling
    shown = config_change.preview("sync_installed_copies")
    assert shown["nothing_to_do"] and shown["targets"] == [], shown["summary"]
    assert {item["path"] for item in shown["skipped"]} == {
        str(config / CHAIN / "send_event.py"), str(config / CHAIN / "workflow_reminder.py")}


def _sync(now: int = 1000) -> dict:
    shown = config_change.preview("sync_installed_copies", now=now)
    return config_change.apply("sync_installed_copies", shown["confirm_token"], "同步", now=now + 10)


def test_a_switch_never_removes_a_stub_the_registration_still_names(stale_install):
    """E11 switches the chain but never rewrites settings.json, so it removes no entry stub (design §3.5:
    a stub goes only after the registration naming it was withdrawn; a missing script exits 2, which blocks)."""
    root, config = stale_install
    chain = config / CHAIN
    registered = chain / "workflow_reminder.py"  # settings.json keeps naming it: E11 leaves the registration
    installer = root / "install.py"  # the next checkout retires workflow_reminder.py
    installer.write_text(installer.read_text(encoding="utf-8").replace('("workflow_reminder.py", "", 5), ', ""),
                         encoding="utf-8")
    _sync()
    for folder in (chain / "versions").iterdir():  # a day later, one more release
        os.utime(folder, (0, 0))
    rebuild(root, "session_bootstrap.py")
    _sync(2000)
    assert len(list((chain / "versions").iterdir())) == 2, "the version before the previous one was pruned"
    assert registered.read_bytes() == hook_versions.stub_bytes()
    ran = subprocess.run([sys.executable, str(registered)], input="{}", capture_output=True, text=True, timeout=60)
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "", ""), "the stub of a retired entry runs nothing"


def test_a_flat_chain_s_retired_entry_becomes_a_stub_that_outlives_the_legacy_version(isolated_home, tmp_path,
                                                                                    monkeypatch):
    """A flat chain migrates while an entry it still registers is retired (design D2, §5.2): E11 never
    rewrites settings.json, so the retired entry must hold a stub after the switch, and keep it when the
    legacy version holding its old bytes is pruned (a registered script that is missing exits 2)."""
    root = make_source_tree(tmp_path / "checkout")
    installer = root / "install.py"
    installer.write_text(installer.read_text(encoding="utf-8") + 'RETIRED_HOOK_SCRIPTS = ("old_gate.py",)\n',
                         encoding="utf-8")
    monkeypatch.setattr(copies, "_api_source_root", lambda: root)
    copies._cache.clear()
    config = install_copies(isolated_home, root)
    chain = config / CHAIN
    shutil.rmtree(chain)  # the same files, as an older installer laid them out: flat, no CURRENT
    chain.mkdir(parents=True)
    for name in (*release_of(root).files, "old_gate.py"):
        (chain / name).write_text(f"# {name} as installed flat\n", encoding="utf-8")
    retired = chain / "old_gate.py"  # settings.json still registers it: E11 leaves the registration
    _sync()
    assert _running(config) and retired.read_bytes() == hook_versions.stub_bytes()
    for folder in (chain / "versions").iterdir():  # a day later, one more release
        os.utime(folder, (0, 0))
    rebuild(root, "session_bootstrap.py")
    _sync(2000)
    assert not any("-legacy-" in folder.name for folder in (chain / "versions").iterdir()), "legacy pruned"
    ran = subprocess.run([sys.executable, str(retired)], input="{}", capture_output=True, text=True, timeout=60)
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "", ""), "the stub of a retired entry runs nothing"


@pytest.mark.parametrize("level", ["file", "folder"])
def test_apply_never_replaces_a_link_that_appears_after_the_plan(stale_install, tmp_path, monkeypatch, level):
    import os

    _root, config = stale_install
    shown = config_change.preview("sync_installed_copies", now=1000)
    real = config_change.CHANGES["sync_installed_copies"]
    target = config / "commands" / "os-doctor.md"
    kept = tmp_path / "doctor.md" if level == "file" else tmp_path / "commands" / "os-doctor.md"

    def plan_then_link():
        plan = real.plan()  # the apply's own fresh plan still matches the token
        if level == "file":
            os.rename(target, kept)
            target.symlink_to(kept)
        else:  # the folder moves away and is linked back: the file itself stays a plain file
            os.rename(config / "commands", tmp_path / "commands")
            (config / "commands").symlink_to(tmp_path / "commands", target_is_directory=True)
        return plan

    monkeypatch.setitem(config_change.CHANGES, "sync_installed_copies",
                        config_change.ChangeSpec(real.name, real.description, plan_then_link, write=real.write))
    with pytest.raises(ConfigChangeError, match="link") as caught:
        config_change.apply("sync_installed_copies", shown["confirm_token"], "yes", now=1010)
    assert caught.value.partial["failed_target"]["path"] == str(target)
    assert kept.read_text(encoding="utf-8") == OLD_DOCTOR
    assert not list(target.parent.glob("os-doctor.md.bak-aiteam-*"))
    assert not list(tmp_path.rglob("os-doctor.md.bak-aiteam-*")), "no backup through the link either"


async def test_a_folder_moved_away_and_linked_back_voids_the_token_and_is_named(stale_install, tmp_path,
                                                                                monkeypatch):
    """Every file keeps bytes, size and times; only the identity of the folder level shows the change."""
    import os

    from aiteam.mcp.tools import infra

    _root, config = stale_install
    monkeypatch.setattr(infra, "_api_call", lambda *a, **k: {"success": False})
    tool = _tools(infra)["os_config_change"]
    hooks = config / "hooks" / "ai-team-os"
    shown = await tool("sync_installed_copies")
    assert any(target["path"].startswith(str(hooks)) for target in shown["targets"])

    moved = tmp_path / "dotfiles" / "ai-team-os"
    moved.parent.mkdir()
    os.rename(hooks, moved)
    hooks.symlink_to(moved, target_is_directory=True)
    before = _snapshot(moved)
    applied = await tool("sync_installed_copies", shown["confirm_token"], "同步 OS 装机面")
    assert applied["success"] is False and "preview" in applied["error"]
    assert _snapshot(moved) == before, "nothing written or backed up"

    again = await tool("sync_installed_copies")
    assert not any(target["path"].startswith(str(hooks)) for target in again["targets"])
    named = {item["path"]: item["link"] for item in again["skipped"]}
    assert named == {str(hooks): str(hooks)}, "the whole chain is the user's arrangement, named once"


def test_a_config_folder_that_is_a_link_is_synced_through_the_link(stale_install, tmp_path):
    """Maintainer ruling 2026-11-29: the config folder itself may be a link; the copies are offered and written."""
    import os

    root, config = stale_install
    real = tmp_path / "dotfiles" / "claude"
    real.parent.mkdir()
    os.rename(config, real)
    config.symlink_to(real, target_is_directory=True)
    copies._cache.clear()
    shown = config_change.preview("sync_installed_copies", now=1000)
    assert len(shown["targets"]) == 2 and shown["skipped"] == []
    config_change.apply("sync_installed_copies", shown["confirm_token"], "yes", now=1010)
    new = release_of(root).name
    assert (real / CHAIN / "CURRENT").read_text(encoding="utf-8") == f"{new}\n"
    assert _md5(real / CHAIN / "versions" / new / "send_event.py") == _md5(root / "plugin" / "hooks" / "send_event.py")
    assert config.is_symlink()


def test_a_circular_link_is_named_in_the_preview_not_an_error(stale_install):
    """Review round 9: a hooks folder that is a link to itself is skipped and named; the preview still works."""
    import os

    _root, config = stale_install
    hooks = config / "hooks" / "ai-team-os"
    shutil.rmtree(hooks)
    os.symlink(hooks, hooks)  # a loop
    copies._cache.clear()
    shown = config_change.preview("sync_installed_copies", now=1000)
    assert [target["path"] for target in shown["targets"]] == [str(config / "commands" / "os-doctor.md")]
    assert shown["skipped"] and {item["link"] for item in shown["skipped"]} == {str(hooks)}


def test_a_config_link_pointed_at_an_identical_copy_after_the_preview_voids_the_token(stale_install, tmp_path):
    """Review round 9: the token binds the physical config folder, not only the bytes under it."""
    import os
    import shutil

    _root, config = stale_install
    real = tmp_path / "claude-real"
    os.rename(config, real)
    config.symlink_to(real, target_is_directory=True)
    copies._cache.clear()
    token = config_change.preview("sync_installed_copies", now=1000)["confirm_token"]
    copy = tmp_path / "claude-copy"
    shutil.copytree(real, copy, symlinks=True)
    config.unlink()
    config.symlink_to(copy, target_is_directory=True)
    before = {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()}
    with pytest.raises(ConfigChangeError, match="changed since the preview"):
        config_change.apply("sync_installed_copies", token, "yes", now=1010)
    assert {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()} == before


def test_an_e11_batch_stays_on_the_physical_config_folder_it_started_with(stale_install, tmp_path, monkeypatch):
    import os
    import shutil

    root, config = stale_install
    real = tmp_path / "claude-real"
    os.rename(config, real)
    config.symlink_to(real, target_is_directory=True)
    copies._cache.clear()
    shown = config_change.preview("sync_installed_copies", now=1000)
    copy = tmp_path / "claude-copy"
    shutil.copytree(real, copy, symlinks=True)
    before_copy = {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()}
    real_write = config_change.CHANGES["sync_installed_copies"].write
    repointed = []

    def write(target):
        real_write(target)
        if not repointed:  # the config link is pointed elsewhere in the middle of the batch
            repointed.append(target.path)
            config.unlink()
            config.symlink_to(copy, target_is_directory=True)

    spec = config_change.CHANGES["sync_installed_copies"]
    monkeypatch.setitem(config_change.CHANGES, "sync_installed_copies",
                        config_change.ChangeSpec(spec.name, spec.description, spec.plan, write=write))
    config_change.apply("sync_installed_copies", shown["confirm_token"], "yes", now=1010)
    assert {p: p.read_bytes() for p in copy.rglob("*") if p.is_file()} == before_copy
    assert (real / CHAIN / "CURRENT").read_text(encoding="utf-8") == f"{release_of(root).name}\n"
    assert _md5(real / "commands" / "os-doctor.md") == _md5(root / "plugin" / "commands" / "os-doctor.md")
