"""Exercise explicit launches at the HTTP boundary without opening real windows."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from aiteam.api import channel_identity, launch_arrivals, settings_file
from aiteam.api.session_launch import files, settings, windows
from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import ChannelSessionIdentity, HarnessId, LaunchOutcome, SessionLaunch

LAUNCHES = "/api/session-launches"
SETTINGS = "/api/settings/session-launch"


def run(awaitable):
    return asyncio.get_event_loop().run_until_complete(awaitable)


@pytest.fixture
def windows_seen(repo_and_client, tmp_path, monkeypatch):
    repo, _ = repo_and_client
    seen = []

    async def open_window(row, folder, *, focus):
        seen.append((row.id, focus, (folder / "prompt.txt").read_text()))
        return LaunchOutcome(status="opened", actual_where="terminal")

    async def availability():
        return {"orca": "orca_not_running", "terminal": None, "manual": None}

    monkeypatch.setattr(files, "os_data_dir", lambda: tmp_path)
    monkeypatch.setattr(settings_file, "os_data_dir", lambda: tmp_path)
    monkeypatch.setattr(windows, "open_window", open_window)
    monkeypatch.setattr(windows, "availability", availability)
    monkeypatch.setattr(settings, "_enabled", True)
    monkeypatch.setattr(settings, "_unavailable", None)
    monkeypatch.setattr(launch_arrivals, "_db_url", None)
    monkeypatch.setattr(launch_arrivals, "_pending", False)
    run(launch_arrivals.start(repo))
    return seen


@pytest.fixture
def registered(repo_and_client, tmp_path, windows_seen):
    repo, _ = repo_and_client
    project = tmp_path / "项目"
    cwd = project / ".worktrees" / "new"
    cwd.mkdir(parents=True)
    run(repo.create_project(name="outer", root_path=str(tmp_path)))
    inner = run(repo.create_project(name="nested", root_path=str(project)))
    return inner.id, {"host": "codex", "cwd": str(cwd), "prompt": "-hello\n\n"}


@pytest.fixture
def claude_sender(repo_and_client, registered):
    repo, _ = repo_and_client
    project, _ = registered
    identity = ChannelSessionIdentity(
        project_id=project, harness=HarnessId.CLAUDE_CODE, session_id=str(uuid4()), base_name="cc-source-1234",
    )
    assert run(ChannelIdentityStore(repo.db_url).create(identity)) == "created"
    return identity


def test_settings_available_without_opening_a_window(integration_client, windows_seen):
    response = integration_client.get(SETTINGS)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["agent_enabled"] is True and data["available"] is True
    assert data["methods"]["orca"] == "orca_not_running"
    assert all(value == 0 for value in data["counts_24h"].values())
    assert integration_client.get(LAUNCHES).json()["data"] == []
    assert not windows_seen and not files.launch_root().exists()


@pytest.mark.parametrize(("language", "notice"), [
    ("zh", "检查 Orca 超时。尚未开窗，请稍后重试或选择终端。"),
    ("en", "The Orca check timed out. No window was opened. Try again or choose Terminal."),
], ids=["zh", "en"])
def test_probe_timeout_has_its_own_notice_and_saved_reason(
    repo_and_client, registered, monkeypatch, language, notice,
):
    async def timed_out(row, folder, *, focus):
        return LaunchOutcome(status="failed", reason="orca_probe_timeout")

    monkeypatch.setattr(windows, "open_window", timed_out)
    _, client = repo_and_client
    settings_file.update_config({"language_mode": language})
    _, body = registered
    created = client.post(LAUNCHES, json=body).json()["data"]
    for record in (created, client.get(f"{LAUNCHES}/{created['id']}").json()["data"]):
        assert record["status"] == "failed" and record["reason"] == "orca_probe_timeout"
        assert record["notice"] == notice
        assert not record["actual_where"] and not record["manual_command"]


def test_registered_subdirectory_with_new_account(repo_and_client, registered, tmp_path, windows_seen):
    repo, client = repo_and_client
    project, body = registered
    account = tmp_path / "fresh 'account"
    account.mkdir()
    task = run(repo.create_task(None, "new task", project_id=project))
    settings_file.update_config({"language_mode": "en"})
    body.update(account_dir=str(account), task_id=task.id[:8], model="test-model[1]:v/2", focus=True)
    response = client.post(LAUNCHES, json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["project_id"] == project and data["task_id"] == task.id
    assert data["source"] == "local" and data["status"] == "opened"
    assert data["account_dir"] == str(account.resolve()) and data["session_id"] is None
    assert not list(account.iterdir())
    assert windows_seen[0][:2] == (data["id"], True)
    source_line = windows_seen[0][2].splitlines()[0]
    assert source_line.startswith("[Launched via AI Team OS | from a local entry")
    assert f" | task {task.id[:8]}]" in source_line
    assert windows_seen[0][2].endswith("\n" + body["prompt"])
    url = f"{LAUNCHES}/{data['id']}"
    assert client.get(url).json()["data"]["prompt"] == body["prompt"]
    assert client.get(LAUNCHES, params={"project_id": project, "status": "opened"}).json()["total"] == 1
    assert client.get(LAUNCHES, params={"status": "arrived"}).json()["total"] == 0
    assert client.get(LAUNCHES, params={"project_id": "other"}).json()["total"] == 0
    assert client.get(f"{LAUNCHES}/{uuid4()}").status_code == 404
    counts = client.get(SETTINGS).json()["data"]["counts_24h"]
    assert counts["opened"] == counts["total"] == 1


def test_agent_switch_keeps_local_entry_available(integration_client, registered, windows_seen):
    _, body = registered
    client = integration_client
    settings_file.update_config({"other": 42})
    response = client.put(SETTINGS, json={"agent_enabled": False})
    assert response.json()["data"]["agent_enabled"] is False
    config = settings_file.load_config()
    assert not config[settings.KEY] and config["other"] == 42
    settings.start(config, None)
    for headers in ({"X-CC-Session-Id": "cc"}, {"X-Aiteam-Mcp-Session-Id": "http"},
                    {"X-CC-Session-Id": "cc", "X-Aiteam-Mcp-Session-Id": "http"},
                    {"X-Aiteam-Launch-Caller": "mcp"},
                    {"X-Aiteam-Launch-Caller": "mcp", "X-CC-Config-Dir": "/tmp/test"}):
        denied = client.post(LAUNCHES, headers=headers, json=body)
        assert denied.status_code == 403 and denied.json()["detail"]["reason"] == "switched_off"
    assert not windows_seen and not files.launch_root().exists()
    local = client.post(LAUNCHES, json=body).json()["data"]
    assert local["source"] == "local" and len(windows_seen) == 1
    assert client.put(SETTINGS, json={"agent_enabled": "false"}).status_code == 422
    assert client.get(LAUNCHES).json()["total"] == 1


def test_claude_source_uses_default_name_and_preassigns_new_id(
    integration_client, registered, windows_seen, claude_sender,
):
    client = integration_client
    _, body = registered
    sender = claude_sender.session_id
    response = client.post(LAUNCHES, json={**body, "host": "claude_code"}, headers={"X-CC-Session-Id": sender})
    row = response.json()["data"]
    assert row["source"] == "claude" and row["source_session_id"] == sender
    assert row["source_name"] == "cc-source-1234" and row["source_name"] in windows_seen[0][2]
    assert UUID(row["session_id"]) and row["session_id"] != sender
    assert windows_seen[0][1] is False
    codex = client.post(LAUNCHES, json=body, headers={"X-Aiteam-Mcp-Session-Id": "connection"})
    data = codex.json()["data"]
    assert data["source"] == "codex" and data["source_session_id"] == ""


def test_claude_source_uses_current_name_after_rename(repo_and_client, registered, windows_seen, claude_sender):
    repo, client = repo_and_client
    _, body = registered
    sender = claude_sender.session_id
    settings_file.update_config({"language_mode": "zh"})

    # Given the launcher has declared a name and subsequently renamed.
    renamed_at = utc_now()
    for name, at in (("previous-launcher", renamed_at - timedelta(seconds=1)), ("current-launcher", renamed_at)):
        call = channel_identity.declaration(claude_sender, {"name": name}, call_id=name)
        assert run(channel_identity.settle(repo, claude_sender, call, at=at)) is not None

    # When that session requests a launch, read the prompt and the saved launch.
    response = client.post(LAUNCHES, json=body, headers={"X-CC-Session-Id": sender})
    assert response.status_code == 200, response.text
    launch_id = response.json()["data"]["id"]
    saved = client.get(f"{LAUNCHES}/{launch_id}")
    assert saved.status_code == 200, saved.text

    # Then both show the current name, paired with the original host and session.
    row = saved.json()["data"]
    assert row["source_name"] == "current-launcher"
    assert row["source"] == "claude" and row["source_session_id"] == sender
    source_line = windows_seen[0][2].splitlines()[0]
    assert "发起方 current-launcher（Claude Code 会话）｜" in source_line
    assert "previous-launcher" not in source_line
    assert "cc-source-1234" not in source_line


def test_refusals_create_neither_files_nor_records(repo_and_client, registered, tmp_path, windows_seen):
    repo, client = repo_and_client
    _, body = registered
    foreign = run(repo.create_task(None, "foreign task", project_id="elsewhere"))
    link = tmp_path / "outside"
    link.symlink_to(tmp_path.parent, target_is_directory=True)
    for overrides, reason in [
        ({"cwd": str(tmp_path.parent)}, "cwd_not_in_project"),
        ({"cwd": str(tmp_path / "missing")}, "cwd_not_in_project"),
        ({"cwd": "."}, "cwd_not_in_project"),
        ({"cwd": str(link)}, "cwd_not_in_project"),
        ({"account_dir": str(tmp_path / "absent")}, "account_unknown"),
        ({"prompt": ""}, "prompt_invalid"),
        ({"prompt": "a" * 8001}, "prompt_invalid"),
        ({"prompt": "bad\x00"}, "prompt_invalid"),
        ({"prompt": "\x80"}, "prompt_invalid"),
        ({"prompt": "line\r\n"}, "prompt_invalid"),
        ({"model": "bad model"}, "model_invalid"),
        ({"model": "a" * 65}, "model_invalid"),
        ({"task_id": foreign.id}, "task_not_found"),
        ({"task_id": "no-such-task"}, "task_not_found"),
    ]:
        response = client.post(LAUNCHES, json={**body, **overrides})
        assert response.status_code == 422 and response.json()["detail"]["reason"] == reason
    for overrides in ({"command": "extra"}, {"args": []}, {"env": {}}, {"host": "shell"},
                      {"focus": 1}, {"where": "manual"}, {"session_id": str(uuid4())}):
        assert client.post(LAUNCHES, json={**body, **overrides}).status_code == 422
    assert client.post(LAUNCHES, json=body, headers={"Origin": "https://outside.example"}).status_code == 403
    assert not windows_seen and not files.launch_root().exists()
    assert client.get(LAUNCHES).json()["data"] == []


@pytest.mark.parametrize("reason", ["non_loopback", "sync_node", "platform_unsupported", "multi_worker"])
def test_unavailable_never_checks_backends(integration_client, registered, windows_seen, monkeypatch, reason):
    def unexpected():
        pytest.fail("no Orca probes when this process is unavailable")

    monkeypatch.setattr(windows, "availability", unexpected)
    settings.start({}, reason)
    status = integration_client.get(SETTINGS).json()["data"]
    assert not status["available"] and status["reason"] == reason
    response = integration_client.post(LAUNCHES, json=registered[1])
    assert response.status_code == 503 and response.json()["detail"]["reason"] == reason
    assert not windows_seen and not files.launch_root().exists()


def test_opened_age_is_computed_on_read(repo_and_client, registered, windows_seen):
    repo, client = repo_and_client
    project_id, body = registered
    settings_file.update_config({"language_mode": "zh"})
    row = SessionLaunch(**body, project_id=project_id, status="opened", opened_at=utc_now() - timedelta(minutes=3))
    store = SessionLaunchStore(repo.db_url)
    run(store.create(row))
    assert "3 分钟" in client.get(f"{LAUNCHES}/{row.id}").json()["data"]["notice"]
    assert run(store.get(row.id)).status == "opened"
    assert not windows_seen
