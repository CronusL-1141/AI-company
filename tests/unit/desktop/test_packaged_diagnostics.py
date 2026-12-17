"""Preserve the real reason when a packaged CLI or its detached child fails."""

import subprocess
from types import SimpleNamespace

import pytest
from integration import test_desktop_released_install as released
from integration import test_packaged_desktop as packaged
from integration.test_packaged_desktop import Program


@pytest.fixture
def program(tmp_path, monkeypatch):
    runner = object.__new__(Program)
    runner.data = runner.root = runner.work = tmp_path
    runner.env = {}
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: list(args))
    return runner


def test_packaged_update_failure_includes_only_end_of_service_log(program, monkeypatch):
    (program.data / "api-stderr.log").write_bytes(b"old-output" + b"x" * 16384 + b"\xffBind failed 10048")
    failure = subprocess.CompletedProcess(["update"], 1, '{"reason":"child_exited"}', "wrapper error")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: failure)
    with pytest.raises(AssertionError) as caught:
        program.run("aiteam-app", "desktop", "update", "--json")
    detail = str(caught.value)
    assert "child_exited" in detail and "wrapper error" in detail
    assert "Bind failed 10048" in detail and "old-output" not in detail


@pytest.mark.parametrize("output", ["", "invalid json"])
def test_unexpected_adapter_crash_surfaces_stderr_on_expected_rejection(program, monkeypatch, output):
    crash = subprocess.CompletedProcess(["connect"], 1, output, "plugin adapter crashed")
    monkeypatch.setattr(released, "_invoke", lambda *args: crash)
    with pytest.raises(AssertionError, match="plugin adapter crashed"):
        released._adapter(program, "cc", program.root, "connect", success=False)


@pytest.mark.parametrize("legacy", [False, True])
def test_windows_candidate_uses_a_short_disposable_home_for_native_extensions(tmp_path, monkeypatch, legacy):
    # Pytest adds the test name to a long per-user temp path. Loading SQLAlchemy's
    # native modules failed there, even though copying the DLLs succeeded.
    deep = tmp_path / "pytest-of-runneradmin" / "pytest-0" / "test_update_and_restore_real_p0"
    deep.mkdir(parents=True)
    runner = tmp_path / "runner"
    runner.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(packaged, "sys", windows)
    monkeypatch.setattr(released, "sys", windows)
    module = released if legacy else packaged
    monkeypatch.setattr(module, "PAYLOAD", str(tmp_path))

    def stub(folder, monkeypatch, payload):
        return SimpleNamespace(home=folder / "本机 用户", env={}, prefix=[], close=lambda: None)

    monkeypatch.setattr(module, "Program", stub)
    args = () if legacy else (tmp_path,)
    fixture = module.program.__wrapped__(deep, monkeypatch, *args)
    try:
        home = next(fixture).home
        assert home.parent.parent == runner.resolve()
        assert home.parent.is_dir() and home.name == "本机 用户"
    finally:
        fixture.close()
    assert not home.parent.exists() and runner.is_dir() and deep.is_dir()
