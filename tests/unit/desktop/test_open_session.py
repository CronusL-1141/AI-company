"""Exercise the fixed launch entry with no dependencies outside its selected data directory."""

from __future__ import annotations

import pytest


def test_the_terminal_host_does_not_inherit_the_session_that_supplied_a_manual_command(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    from aiteam.api.session_launch import _open_session_host as host_cli
    from aiteam.types import SessionLaunch

    captures = []
    for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "AITEAM_LAUNCH_ID", "AITEAM_DESKTOP_ROOT",
                "AITEAM_BUILD_ID", "AITEAM_DESKTOP_VERSION_DIR", "AITEAM_RUNTIME_MANAGER"):
        monkeypatch.setenv(key, "old-session")
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "user-packages"))

    def capture(args, **kwargs):
        captures.append(kwargs["env"])
        return CompletedProcess(args, 0)

    monkeypatch.setattr(host_cli.subprocess, "run", capture)
    row = SessionLaunch(host="claude_code", project_id="project", cwd=str(tmp_path), session_id="test", prompt="a")
    assert host_cli.execute_host(tmp_path / "stub", row, "a") == 0
    stale = {name for name, value in captures[0].items() if value == "old-session"}
    assert not stale
    assert captures[0]["PYTHONUSERBASE"] == str(tmp_path / "user-packages")


def test_manual_entry_does_not_create_a_missing_database(tmp_path, monkeypatch, capsys):
    from aiteam.api.session_launch.open_session import run_session

    db_path = tmp_path / "missing.sqlite"
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITEAM_DB_PATH", str(db_path))
    assert run_session("a2263925-9789-4daa-a03e-409cf5f1d18b", manual=True) != 0
    assert "数据库" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_native_windows_host_precedes_wrappers_and_account_fallback(tmp_path, monkeypatch):
    from aiteam import executables
    from aiteam.api.session_launch import _open_session_host as host_cli
    from aiteam.types import SessionLaunch

    path_bin = tmp_path / "PATH bin"
    path_bin.mkdir()
    account = tmp_path / "account"
    account_bin = account / executables.CODEX_STANDALONE_BIN
    account_bin.mkdir(parents=True)
    monkeypatch.setattr(host_cli, "_WINDOWS", True)
    monkeypatch.setattr(executables, "PATH_EXTRA_DIRS", (str(tmp_path / "empty fallback"),))
    monkeypatch.delenv(executables.CODEX_ENV, raising=False)
    monkeypatch.setenv("PATH", str(path_bin))

    wrapper = path_bin / "codex.cmd"
    wrapper.touch()
    row = SessionLaunch(host="codex", cwd=str(tmp_path), project_id="project", prompt="hello",
                        account_dir=str(account))
    with pytest.raises(host_cli.UnsupportedHostWrapperError):
        host_cli.find_host(row)

    standalone = account_bin / "codex.exe"
    standalone.touch(mode=0o700)
    assert host_cli.find_host(row) == standalone

    selected = path_bin / "codex.exe"
    selected.touch(mode=0o700)
    assert host_cli.find_host(row) == selected
