"""API detectors against real storage (E07, E08, E09, E10, E14)."""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

import aiteam
from aiteam.clock import utc_now
from aiteam.runtime import provider, upgrade
from aiteam.services.notices import ledger
from aiteam.services.notices.detectors import DetectContext, NoDataError, registration
from aiteam.services.notices.detectors.api_version import ApiVersionDetector
from aiteam.services.notices.detectors.channels import ChannelMentionDetector, MentionInbox
from aiteam.services.notices.detectors.decisions import DecisionsDetector
from aiteam.services.notices.detectors.registration import RegistrationDetector
from aiteam.services.notices.detectors.release import ReleaseDetector
from aiteam.types import NoticeStatus

from .conftest import request, write_json


def _ctx(repo, **values):
    base = dict(host="cc", event="SessionStart", source="startup", session_id="s1", cwd="", project_id="",
                facts={}, now=utc_now(), repo=repo)
    base.update(values)
    return DetectContext(**base)


async def test_decisions_key_changes_with_the_set_and_clears_when_empty(repo):
    detector = DecisionsDetector()
    first = await repo.create_briefing(title="一", project_id="p1")
    [hit] = await detector.detect(_ctx(repo, project_id="p1"))
    assert hit.params == {"n": 1, "title": "一"} and hit.project_id == "p1"
    await repo.create_briefing(title="二")
    [second] = await detector.detect(_ctx(repo, project_id="p1"))
    assert second.key != hit.key and second.params["n"] == 2 and second.params["title"] == "二"
    other = await detector.detect(_ctx(repo, project_id="p2"))
    assert other[0].key != second.key and other[0].params["n"] == 1
    await repo.resolve_briefing(first.id, "done")
    items = await repo.list_briefings(status="pending")
    for item in items:
        await repo.dismiss_briefing(item.id)
    assert await detector.detect(_ctx(repo, project_id="p1")) == []
    assert not detector.applies(_ctx(repo))  # no project and no folder: nobody to tell


async def test_registration_detector_scopes_to_the_folder(repo, tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    real = registration.real_dir(str(work))
    ctx = _ctx(repo, cwd=str(work), facts={"real_dir": real})
    [hit] = await RegistrationDetector().detect(ctx)
    assert hit.key == f"unregistered_dir:{real}" and hit.project_id == f"dir:{real}"
    await registration.dismiss_dir(str(work))
    assert await RegistrationDetector().detect(ctx) == []


async def test_pending_resolves_the_project_once_for_registration_and_installed_clients(
    repo, tmp_path, monkeypatch,
):
    folder = tmp_path / "checkout"
    folder.mkdir()
    resolve = AsyncMock(wraps=registration.resolve_project_id)
    monkeypatch.setattr(registration, "resolve_project_id", resolve)
    await ledger.pending(repo, request(cwd=str(folder)))
    resolve.assert_awaited_once_with(repo, str(folder))


async def test_registration_notice_is_offered_only_in_its_folder(repo, tmp_path):
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    await repo.create_project(name="there", root_path=str(there))
    first = await ledger.pending(repo, request().model_copy(update={"cwd": str(here)}))
    assert "未登记" in first.user_text or "not a registered" in first.user_text
    elsewhere = await ledger.pending(repo, request(session="s2").model_copy(update={"cwd": str(there)}))
    assert elsewhere.user_text == ""


@pytest.mark.parametrize("source", ["resume", "fork", "compact"])
async def test_registration_is_asked_on_startup_and_clear_only(repo, tmp_path, source):
    """A fork inherits the folder of the session it came from, which was asked already."""
    work = tmp_path / "w"
    work.mkdir()
    later = await ledger.pending(repo, request(source=source).model_copy(update={"cwd": str(work)}))
    assert later.user_text == ""
    fresh = await ledger.pending(repo, request(session="s2", source="clear").model_copy(update={"cwd": str(work)}))
    assert "未登记" in fresh.user_text or "not a registered" in fresh.user_text


@pytest.fixture
def upgraded_service(tmp_path, monkeypatch):
    """A running source API published its identity before a package update."""
    package = tmp_path / "src" / "aiteam" / "__init__.py"
    package.parent.mkdir(parents=True)
    package.write_text('__version__ = "99.0.0"')
    monkeypatch.setattr(aiteam, "__file__", str(package))
    address = "http://127.0.0.1:24521"
    monkeypatch.setenv("AITEAM_RUNTIME_MANAGER", "on_demand")
    monkeypatch.setenv("AITEAM_RUNTIME_URL", address)
    entry = {"url": address, "manager": "on_demand", "pid": os.getpid(), "created_at": 12345.0,
             "state": "running", "provider": provider.current().model_dump()}
    write_json(tmp_path / "api-runtime.json", {"notices.db": entry})
    return package, entry


@pytest.mark.parametrize("host", ["cc", "codex"])
async def test_same_version_source_update_reaches_the_session_without_restarting(repo, monkeypatch, host):
    from aiteam.runtime import source_snapshot

    monkeypatch.setenv("AITEAM_RUNTIME_MANAGER", "external")
    monkeypatch.setattr(source_snapshot, "update_hint", lambda: "源码已更新")
    detectors = [ApiVersionDetector()]
    first = await ledger.pending(repo, request(host=host, fallback_language="zh"), registry=detectors)
    assert "源码已更新" in first.user_text and "重启" in first.user_text
    assert "空闲" in first.user_text
    [row], _ = await repo.list_notices(catalog_ids=["api_version_stale"])
    assert row.variant == "source"
    monkeypatch.setattr(source_snapshot, "update_hint", lambda: None)
    await ledger.pending(repo, request(host=host, session="fresh"), registry=detectors)
    assert (await repo.get_notice(row.key)).status == NoticeStatus.CLEARED


async def test_api_version_detector(repo, upgraded_service):
    package, _ = upgraded_service
    detector = ApiVersionDetector()
    [hit] = await detector.detect(_ctx(repo))
    assert hit.params["ver"] == "v99.0.0" and hit.key.endswith(":99.0.0")
    for version in (aiteam.__version__, "0.1.0"):
        package.write_text(f'__version__ = "{version}"')
        assert await detector.detect(_ctx(repo)) == []
    package.write_text('__version__ = read_version()')
    with pytest.raises(NoDataError):
        await detector.detect(_ctx(repo))


@pytest.mark.parametrize("mode", ["foreground", "external", "center", "resident", "different", "prior", "paused"])
async def test_api_notice_ignores_non_candidates(repo, tmp_path, upgraded_service, monkeypatch, mode):
    _, entry = upgraded_service
    if mode == "different":
        entry["provider"]["code_root"] = str(tmp_path / "other")
    elif mode == "prior":
        entry["pid"] += 1
    elif mode == "paused":
        entry.update(state="paused", paused=True)
    else:
        entry["manager"] = mode
        monkeypatch.setenv("AITEAM_RUNTIME_MANAGER", mode)
    write_json(tmp_path / "api-runtime.json", {"notices.db": entry})
    assert await ApiVersionDetector().detect(_ctx(repo)) == []


async def test_busy_api_notice_names_the_pending_version_and_defers_restart(repo, upgraded_service):
    team = await repo.create_team("upgrade", "coordinate")
    member = await repo.create_agent(team.id, "Leader", "leader")
    await repo.update_agent(member.id, status="busy")
    detectors = [ApiVersionDetector()]
    first = await ledger.pending(repo, request(fallback_language="zh"), registry=detectors)
    assert "1 个会话" in first.user_text and "空闲后运行 aiteam service restart" in first.user_text
    assert "99.0.0" in first.user_text and "restart --force" not in first.model_text
    [row], _ = await repo.list_notices(catalog_ids=["api_version_stale"])
    assert row.variant == "busy" and row.params["n"] == 1
    await repo.update_agent(member.id, status="waiting")
    second = await ledger.pending(repo, request(session="s2"), registry=detectors)
    assert "aiteam service restart" in second.user_text
    assert (await repo.get_notice(row.key)).variant == ""


def test_disk_version_rereads_the_package_file(tmp_path):
    init = tmp_path / "aiteam" / "__init__.py"
    init.parent.mkdir()
    init.write_text('__version__ = "1.2.3"')
    mtime = init.stat().st_mtime_ns
    assert upgrade.package_version(tmp_path) == "1.2.3"
    init.write_text('__version__ = "1.2.4"')
    os.utime(init, ns=(mtime, mtime))
    assert upgrade.package_version(tmp_path) == "1.2.4"


async def test_enabled_old_launcher_reaches_only_its_own_host_and_clears_when_removed(
    repo, isolated_home, tmp_path,
):
    from aiteam.services.notices.detectors import REGISTRY
    from tests.integration.install_box import archive

    [detector] = [item for item in REGISTRY if "legacy_startup_entry" in item.catalog_ids]
    checkout = archive("v1.18.2", tmp_path / "old checkout", "src/aiteam", "install.py", "pyproject.toml")
    config = write_json(isolated_home / ".claude.json", {"mcpServers": {"ai-team-os": {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"], "env": {"PYTHONPATH": str(checkout / "src")},
    }}})
    first = await ledger.pending(repo, request(), registry=[detector])
    assert "1.18.2" in first.user_text and "install.py" in first.model_text
    assert str(checkout) in first.model_text and "--update" in first.model_text
    [row], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
    second = await ledger.pending(repo, request(host="codex", session="other"), registry=[detector])
    assert not second.user_text
    assert (await repo.get_notice(row.key)).status == NoticeStatus.ACTIVE
    config.unlink()
    third = await ledger.pending(repo, request(session="again"), registry=[detector])
    assert not third.user_text and (await repo.get_notice(row.key)).status == NoticeStatus.CLEARED


async def test_project_launcher_is_local_to_the_directory_and_cleared_independently(repo, tmp_path):
    from aiteam.services.notices.detectors.legacy_entries import LegacyEntriesDetector
    from tests.integration.install_box import archive

    checkout = archive("v1.18.2", tmp_path / "old checkout", "src/aiteam", "install.py", "pyproject.toml")
    config = write_json(checkout / ".mcp.json", {"mcpServers": {"ai-team-os": {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"], "cwd": str(checkout),
        "env": {"PYTHONPATH": str(checkout / "src")},
    }}})
    detectors = [LegacyEntriesDetector()]
    first = await ledger.pending(repo, request(cwd=str(checkout)), registry=detectors)
    assert "1.18.2" in first.user_text and str(config) in first.model_text
    [row], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
    other = await ledger.pending(repo, request(cwd=str(tmp_path), session="other"), registry=detectors)
    assert not other.user_text and (await repo.get_notice(row.key)).status == NoticeStatus.ACTIVE
    config.unlink()
    await ledger.pending(repo, request(cwd=str(checkout), session="again"), registry=detectors)
    assert (await repo.get_notice(row.key)).status == NoticeStatus.CLEARED


@pytest.mark.usefixtures("public_release")
async def test_release_detector_uses_install_kind_and_keeps_data_when_offline(repo, tmp_path, monkeypatch,
                                                                             isolated_home):
    from aiteam.api import release_updates

    write_json(isolated_home / ".claude/plugins/installed_plugins.json",
               {"plugins": {"ai-team-os@m": [{"version": "1"}]}})
    online = release_updates.ReleaseChecker(tmp_path / "r.json", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"tag_name": "v99.1.0", "draft": False, "prerelease": False})))
    monkeypatch.setattr(release_updates, "release_checker", online)
    [hit] = await ReleaseDetector().detect(_ctx(repo))
    assert hit.variant == "cc_plugin" and hit.key == "release_available:cc:99.1.0"
    assert hit.params["url"].endswith("/v99.1.0") and hit.params["ver"] == "v99.1.0"
    [codex] = await ReleaseDetector().detect(_ctx(repo, host="codex"))
    assert codex.variant == "codex_unknown" and codex.key.startswith("release_available:codex:")

    await ledger.apply_runs(repo, [ledger.DetectorRun(ReleaseDetector(), ReleaseDetector().scope(_ctx(repo)),
                                                      [hit])], utc_now())
    monkeypatch.setattr(release_updates, "release_checker", release_updates.ReleaseChecker(
        tmp_path / "empty.json", transport=httpx.MockTransport(lambda _: httpx.Response(503))))
    offline = await ledger.run_detectors(_ctx(repo), [ReleaseDetector()])
    assert offline[0].findings is None
    await ledger.apply_runs(repo, offline, utc_now())
    assert (await repo.get_notice(hit.key)).status == NoticeStatus.ACTIVE


async def test_channel_detector_and_reminder_cadence(repo):
    await repo.create_channel_message(channel="global", sender="bob", content="请回执\n第二行",
                                      mentions=["leader-cc"], project_id="p1")
    ctx = _ctx(repo, event="UserPromptSubmit", mention_inbox=MentionInbox("leader-cc"), project_id="p1")
    [hit] = await ChannelMentionDetector().detect(ctx)
    assert hit.params["sender"] == "bob" and hit.params["n"] == 1
    assert 'channel_read_ack(channel="global", reader="leader-cc", project_id="p1"' in hit.params["details"]
    assert "last_read_at=<created_at of the last message you read>" in hit.params["details"]

    def prompt(emitted=()):
        return request(event="UserPromptSubmit", emitted=list(emitted)).model_copy(
            update={"reader": "leader-cc", "project_id": "p1"})

    now = utc_now()
    first = await ledger.pending(repo, prompt(), now=now)
    assert "bob mentioned you in global (1 new), passed to Claude" in first.user_text
    assert "channel_read_ack" in first.model_text
    reminders = []
    emitted = first.delivery_ids
    for index in range(1, 7):
        response = await ledger.pending(repo, prompt(emitted), now=now + timedelta(seconds=index))
        emitted = []
        assert response.user_text == ""
        reminders.append("[channel unread]" in response.model_text)
    assert reminders == [False, True, False, False, True, False]
    # A newer message is a new key: shown again with a user line.
    await repo.create_channel_message(channel="global", sender="amy", content="again",
                                      mentions=["leader-cc"], project_id="p1")
    newer = await ledger.pending(repo, prompt(), now=now + timedelta(seconds=30))
    assert "amy" in newer.user_text
    cursor_at = utc_now() + timedelta(seconds=1)
    await repo.set_channel_cursor(reader="leader-cc", channel="global", project_id="p1", last_read_at=cursor_at)
    await ledger.pending(repo, prompt(newer.delivery_ids), now=now + timedelta(seconds=40))
    rows, _ = await repo.list_notices(statuses=["active"], catalog_ids=["channel_mention"])
    assert rows == []


async def test_channel_detector_needs_reader_and_project(repo):
    detector = ChannelMentionDetector()
    inbox = MentionInbox("leader-cc")
    assert not detector.applies(_ctx(repo, mention_inbox=inbox))
    assert not detector.applies(_ctx(repo, project_id="p1"))
    assert detector.applies(_ctx(repo, mention_inbox=inbox, project_id="p1"))


async def test_removed_legacy_entry_is_not_offered_after_its_line_was_held(repo, isolated_home, tmp_path):
    from aiteam.services.notices.detectors.legacy_entries import LegacyEntriesDetector
    from tests.integration.install_box import archive

    checkout = archive("v1.18.2", tmp_path / "old checkout", "src/aiteam", "install.py", "pyproject.toml")
    entry = write_json(isolated_home / ".claude.json", {"mcpServers": {"ai-team-os": {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"], "env": {"PYTHONPATH": str(checkout / "src")},
    }}})
    detectors = [LegacyEntriesDetector()]
    for index in range(2):
        await ledger.register(repo, key=f"api_version_stale:budget-{index}", catalog_id="api_version_stale",
                              params={"old": "v1", "ver": "v2"})
    start = await ledger.pending(repo, request(), registry=detectors)
    assert len(start.delivery_ids) == 2 and "1.18.2" not in start.user_text
    [row], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
    entry.unlink()
    prompt = await ledger.pending(repo, request(event="UserPromptSubmit", emitted=start.delivery_ids),
                                  registry=detectors)
    assert "1.18.2" not in prompt.user_text
    assert (await repo.get_notice(row.key)).status == NoticeStatus.CLEARED
