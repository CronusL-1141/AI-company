"""A detached HTTP request delegates once to the shared checked operation."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiteam.runtime import restart_worker


@pytest.mark.parametrize("ok", [True, False])
def test_worker_attempts_restart_once_on_the_pinned_listener(monkeypatch, caplog, ok):
    from aiteam import runtime
    from aiteam.types import RuntimeStatus

    url = "http://127.0.0.1:18765"
    source_root = "/tmp/folder with spaces"
    calls = []

    def apply(action, **kwargs):
        calls.append((action, kwargs))
        return RuntimeStatus(ok=ok, state="running" if ok else "conflict",
                             reason="" if ok else "ownership_unverified",
                             message="" if ok else "API 进程已更换")

    monkeypatch.setattr(runtime, "apply", apply)

    database = Path("/tmp/service db")
    assert restart_worker.main([url, str(database), "123", "456.5", "--force",
                                f"--source-root={source_root}"]) == int(not ok)
    assert calls == [("restart", {
        "url": url, "db_path": database, "expected_pid": 123, "expected_created_at": 456.5,
        "force": True, "source_root": source_root,
    })]
    assert ("API 进程已更换" in caplog.text) is not ok


@pytest.mark.parametrize(("platform", "managed"), [
    ("linux", True), ("linux", False), ("darwin", True), ("win32", True), ("win32", False),
])
def test_login_handoff_keeps_only_the_installed_target_outside_the_service_job(
    monkeypatch, tmp_path, platform, managed,
):
    child = Mock()
    system = "nt" if platform == "win32" else "posix"
    from aiteam.types import RuntimeProvider

    version = tmp_path / "app $install" / "versions/candidate"
    version.mkdir(parents=True)
    (version / "build.json").write_text("{}")
    executable = str(version / "python/bin/python3.12")
    target = RuntimeProvider(kind="desktop", code_root=str(version / "python/lib/site-packages"), python=executable)
    monkeypatch.setattr(restart_worker.provider, "current", lambda: target)
    monkeypatch.setattr(restart_worker, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(restart_worker, "os", SimpleNamespace(name=system, environ=os.environ))
    monkeypatch.setattr(restart_worker, "subprocess", SimpleNamespace(
        Popen=child, DEVNULL=-3, CREATE_NEW_PROCESS_GROUP=1, DETACHED_PROCESS=2, CREATE_BREAKAWAY_FROM_JOB=4,
    ))
    monkeypatch.setattr(restart_worker.process, "stderr_path", lambda: tmp_path / "worker.log")
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("AITEAM_BUILD_ID", "candidate")
    monkeypatch.setenv("AITEAM_RUNTIME_MANAGER", "resident" if managed else "on_demand")
    monkeypatch.setenv("AITEAM_API_URL", "http://localhost:18765")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ACCESS_TOKEN", "fixture")
    monkeypatch.setenv("CODEX_THREAD_ID", "test-only")
    monkeypatch.setenv("AITEAM_UNRELATED", "omit-me")
    parameters = ["off", "123", "456.5"]
    restart_worker.start_control_process(tmp_path / "app.db", "resident", parameters)
    child.assert_called_once()
    command = child.call_args.args[0]
    options = child.call_args.kwargs
    assert not options.get("shell") and options["close_fds"]
    assert not {"CLAUDE_CODE_SESSION_ACCESS_TOKEN", "CODEX_THREAD_ID",
                "AITEAM_RUNTIME_MANAGER", "AITEAM_API_URL"}.intersection(options["env"])
    assert options["creationflags"] == ((7 if managed else 3) if system == "nt" else 0)
    if platform == "linux" and managed:
        assert command[:5] == ["systemd-run", "--user", "--collect", "--service-type=exec", "--quiet"]
        assert "--setenv=AITEAM_BUILD_ID=candidate" in command
        assert f"--setenv=AITEAM_DB_PATH={tmp_path / 'app.db'}" in command
        assert not any("omit-me" in arg for arg in command)
        command = command[command.index("--") + 1:]
        executable = executable.replace("$", "$$")
    assert command == [executable, "-m", "aiteam.desktop.resident_handoff", *parameters]
