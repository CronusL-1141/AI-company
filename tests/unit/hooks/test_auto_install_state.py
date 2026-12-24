"""auto_install: install-state, PEP 668, no re-run after a failure, the chain self-heal (design §7.2, E02-E05, E12).

main() runs in-process against a throwaway plugin tree and HOME; pip is the
only thing replaced, and every call to it is counted.
"""

from __future__ import annotations

import importlib.util
import json
import os
import site
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from testlib import use_home

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def ai(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("auto_install_state_test", REPO_ROOT / "plugin/hooks/auto_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    use_home(monkeypatch, home)
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/session_bootstrap.py"', "timeout": 15},
    ]}]}}))
    for name in ("auto_install.py", "session_bootstrap.py", "user_notice.py"):
        (plugin / "hooks" / name).write_text(f"# {name}\n")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(module, "_self_heal_interpreter", lambda: None)
    # The package is the self-heal's own, whatever pip recorded on this machine (the integration
    # test test_self_heal_package_owner.py runs that judgment against real records).
    monkeypatch.setattr(module, "_editable_tree", lambda: None)
    module.test_home = home
    module.test_plugin = plugin
    module.pip_calls = []
    return module


def _versions(ai, monkeypatch, plugin="1.14.0", installed="1.13.0"):
    (ai.test_plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": plugin}))
    monkeypatch.setattr(ai, "_installed_version", lambda: installed)


def _pip(ai, monkeypatch, ok=True, error=None):
    def fake(upgrade):
        ai.pip_calls.append(upgrade)
        state = ai._user_notice().read_install_state()
        ai.state_during_pip = state
        return ok, error
    monkeypatch.setattr(ai, "_pip_install", fake)


def _state(ai) -> dict:
    return ai._user_notice().read_install_state()


def _next_run(ai, session: str) -> None:
    """A new hook process: fresh one-document latch, the given session on stdin."""
    ai._user_notice()._WROTE_DOCUMENT = False
    ai._read_payload = lambda: {"session_id": session, "source": "startup"}


def _line(capsys) -> str:
    out = capsys.readouterr().out
    return json.loads(out).get("systemMessage", "") if out else ""


def test_state_says_installing_before_pip_and_installed_after(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch)
    _pip(ai, monkeypatch)
    ai.main()
    during = ai.state_during_pip
    assert during["phase"] == "installing" and during["attempt"] == 1
    assert during["plugin_version"] == "1.14.0" and during["interpreter"] == sys.executable
    assert during["pid"] == os.getpid() and time.time() - during["started_at"] < 60
    assert _state(ai)["phase"] == "installed"
    assert _line(capsys) == "[AI Team OS] 已升级到 v1.14.0（原 v1.13.0），重启 Claude Code 后生效"


def test_fresh_install_line(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed=None)
    _pip(ai, monkeypatch)
    ai.main()
    assert ai.pip_calls == [False]
    assert _line(capsys) == "[AI Team OS] v1.14.0 已装好，重启 Claude Code 后生效"


def test_a_killed_install_counts_the_next_attempt(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch)
    ai._write_install_state(ai._user_notice(), {
        "phase": "installing", "plugin_version": "1.14.0", "attempt": 1,
        "started_at": time.time() - 400, "pid": 999999})
    _pip(ai, monkeypatch)
    ai.main()
    assert ai.state_during_pip["attempt"] == 2


def test_a_running_install_is_not_started_twice(ai, monkeypatch, capsys):
    # The other session start is a live process of our own. os.getppid() is not one
    # once the test run is orphaned: ppid 1 answers EPERM, which reads as "not alive".
    installer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _versions(ai, monkeypatch)
        ai._write_install_state(ai._user_notice(), {
            "phase": "installing", "plugin_version": "1.14.0", "attempt": 1,
            "started_at": time.time() - 5, "pid": installer.pid})
        _pip(ai, monkeypatch)
        ai.main()
        assert ai.pip_calls == []
        assert capsys.readouterr().out == "", "session_bootstrap shows the progress line"
    finally:
        installer.kill()
        installer.wait()


_REFUSED = "error: externally-managed-environment\n\n× This environment is externally managed"


@pytest.mark.parametrize(("error", "reason"), [
    pytest.param(_REFUSED, "pep668", id="pep668"),
    pytest.param("ERROR: Package requires a different Python: 3.10.4 not in '>=3.11'", "python_old",
                 id="requires-python"),
    pytest.param("ERROR: Cannot find command 'git' - do you have 'git' installed?", "no_git", id="git"),
    pytest.param("fatal: unable to access 'https://github.com/x': Could not resolve host: github.com",
                 "network", id="network"),
    pytest.param("/opt/homebrew/bin/python3.13: No module named pip", "unknown", id="unknown"),
])
def test_failure_reasons(ai, error, reason):
    assert ai._failure_reason(error) == reason


class _Pip:
    """What `python -m pip` answers, one answer per run; the arguments of each run."""

    def __init__(self, ai, monkeypatch, *answers: str) -> None:
        self.runs, left = [], list(answers)

        def run(args, **_kwargs):
            self.runs.append(args[3:])
            error = left.pop(0)
            return SimpleNamespace(returncode=1 if error else 0, stdout="", stderr=error)

        monkeypatch.setattr(ai, "subprocess", SimpleNamespace(run=run))
        monkeypatch.setattr(ai, "_preflight_failure", lambda: None)


def test_a_python_that_takes_no_packages_gets_them_in_the_users_own_directory(ai, monkeypatch, capsys):
    """Homebrew's, or a Linux distribution's (PEP 668): no command to type, and the user reads where it went."""
    _versions(ai, monkeypatch, installed=None)
    monkeypatch.setenv("PYTHONUSERBASE", str(ai.test_home / "Library" / "Python" / "3.14"))
    monkeypatch.setattr(site, "USER_BASE", None)
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    pip = _Pip(ai, monkeypatch, _REFUSED, "")
    ai.main()
    assert pip.runs == [["install", ai.GITHUB_URL],
                        ["install", ai.GITHUB_URL, "--user", "--break-system-packages"]]
    where = os.path.join("~", "Library", "Python", "3.14")
    assert _line(capsys) == f"[AI Team OS] v1.14.0 已装进你的用户目录 {where}，重启 Claude Code 后生效"
    assert _state(ai)["phase"] == "installed"


def _loads_user_directory(monkeypatch, base, copy) -> None:
    """This Python reads the user's directory `base`; the installed package is at `copy`."""
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setattr(site, "USER_SITE", str(base))
    monkeypatch.setitem(sys.modules, "aiteam", SimpleNamespace(__file__=str(copy / "aiteam" / "__init__.py")))


def test_an_update_of_the_copy_in_the_users_directory_goes_there_again(ai, monkeypatch, capsys, tmp_path):
    _versions(ai, monkeypatch)
    _loads_user_directory(monkeypatch, tmp_path / "user", tmp_path / "user")
    pip = _Pip(ai, monkeypatch, _REFUSED, "")
    ai.main()
    assert pip.runs[1] == ["install", "--upgrade", ai.GITHUB_URL, "--user", "--break-system-packages"]
    assert _state(ai)["phase"] == "installed"


def test_a_copy_forced_into_the_systems_python_is_not_shadowed_by_a_second_one(ai, monkeypatch, capsys, tmp_path):
    """The service would go on starting from the old one, while the user reads that the update is done."""
    _versions(ai, monkeypatch)
    _loads_user_directory(monkeypatch, tmp_path / "user", tmp_path / "system")
    pip = _Pip(ai, monkeypatch, _REFUSED)
    ai.main()
    assert len(pip.runs) == 1 and _state(ai)["reason"] == "pep668"
    assert _line(capsys).startswith("[AI Team OS] 依赖安装失败：系统 Python 禁止 pip 安装")


def test_a_python_that_ignores_the_users_directory_gets_nothing_there(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed=None)
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)  # PYTHONNOUSERSITE
    pip = _Pip(ai, monkeypatch, _REFUSED)
    ai.main()
    assert len(pip.runs) == 1 and _state(ai)["reason"] == "pep668"


def test_only_that_refusal_is_answered_with_the_users_directory(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch)
    pip = _Pip(ai, monkeypatch, "ERROR: something else")
    ai.main()
    assert pip.runs == [["install", "--upgrade", ai.GITHUB_URL]]
    assert _state(ai)["reason"] == "unknown"


def test_the_second_try_says_why_it_failed(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed=None)
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    pip = _Pip(ai, monkeypatch, _REFUSED, "fatal: Could not resolve host: github.com")
    ai.main()
    assert len(pip.runs) == 2 and _state(ai)["reason"] == "network"
    assert _line(capsys) == "[AI Team OS] 依赖安装失败：网络不通。对 Claude 说「诊断 OS 安装」"


def test_failure_is_not_retried_every_session(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch)
    _pip(ai, monkeypatch, ok=False, error="fatal: Could not resolve host: github.com")
    _next_run(ai, "s1")
    ai.main()
    first = _line(capsys)
    assert first == "[AI Team OS] 依赖安装失败：网络不通。对 Claude 说「诊断 OS 安装」"
    state = _state(ai)
    assert (state["phase"], state["reason"], len(state["err_hash"])) == ("failed", "network", 8)
    # Next session start: no pip, same line.
    _next_run(ai, "s2")
    ai.main()
    assert ai.pip_calls == [True]
    assert _line(capsys) == first
    # Same session again: no pip and no second line.
    _next_run(ai, "s2")
    ai.main()
    assert ai.pip_calls == [True] and capsys.readouterr().out == ""


@pytest.mark.parametrize("change", ["plugin_version", "interpreter", "a_day_later"])
def test_failure_is_retried_when_something_changed(ai, monkeypatch, capsys, change):
    _versions(ai, monkeypatch)
    ai._write_install_state(ai._user_notice(), {
        "phase": "failed", "plugin_version": "1.14.0", "interpreter": sys.executable, "reason": "network",
        "err_hash": "abcd1234", "failed_at_ts": time.time() - 60, "attempt": 1})
    if change == "plugin_version":
        _versions(ai, monkeypatch, plugin="1.14.1")
    elif change == "interpreter":
        monkeypatch.setattr(sys, "executable", "/opt/other/python3")
    else:
        state = _state(ai)
        state["failed_at_ts"] = time.time() - 25 * 3600
        ai._write_install_state(ai._user_notice(), state)
    _pip(ai, monkeypatch)
    ai.main()
    assert ai.pip_calls == [True]


def test_old_python_fails_without_running_pip(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch)
    _pip(ai, monkeypatch)
    monkeypatch.setattr(ai, "_preflight_failure", lambda: "python_old")
    monkeypatch.setattr(ai, "_python_version", lambda: "3.9.6")
    ai.main()
    assert ai.pip_calls == []
    expected = "[AI Team OS] 依赖安装失败：Python 版本低于 3.11（当前 3.9.6）。对 Claude 说「诊断 OS 安装」"
    assert _line(capsys) == expected


# ---------------------------------------------------------------------------
# Main-chain content self-heal (E12)
# ---------------------------------------------------------------------------


def _core(ai):
    return ai._hook_core(ai._user_notice())


def _converged(ai) -> Path:
    ai._sync_main_chain(_core(ai))
    runtime = ai.test_home / ".claude" / "hooks" / "ai-team-os"
    status = ai._hook_versions().current(ai.test_home / ".claude", runtime)
    assert status.whole and "session_bootstrap.py" in status.manifest.entries
    assert not (runtime / "auto_install.py").exists()
    return runtime


def _running(ai, runtime: Path):
    """What the chain runs now (hook_versions.current, the one judge)."""
    return ai._hook_versions().current(ai.test_home / ".claude", runtime)


def _rebuild_plugin(ai, name: str = "session_bootstrap.py", text: str = "# rebuilt\n") -> None:
    """The plugin was updated: one of its hook files has other bytes, so the chain is behind."""
    (ai.test_plugin / "hooks" / name).write_text(text)


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """{relative path: (bytes, mtime_ns)} of every file under ``folder``."""
    return {str(path.relative_to(folder)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(folder.rglob("*")) if path.is_file()}


def test_current_and_identical_is_silent(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed="1.14.0")
    _converged(ai)
    _pip(ai, monkeypatch)
    ai.main()
    assert capsys.readouterr().out == "" and ai.pip_calls == []


def test_an_outdated_copy_is_resynced_and_reported(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed="1.14.0")
    runtime = _converged(ai)
    before = _running(ai, runtime).name
    # The plugin moved on: one hook rebuilt, one support module added.
    _rebuild_plugin(ai, "session_bootstrap.py", "# session_bootstrap.py, rebuilt\n")
    _rebuild_plugin(ai, "hook_delivery.py", "# hook_delivery.py\n")
    _next_run(ai, "s1")
    ai.main()
    assert _line(capsys) == "[AI Team OS] 已自动同步 2 个落后的 hook 副本，即刻生效"
    status = _running(ai, runtime)
    assert status.whole and status.name != before and status.previous == before
    assert (runtime / "versions" / status.name / "session_bootstrap.py").read_text() == \
        "# session_bootstrap.py, rebuilt\n"
    assert (runtime / "versions" / status.name / "hook_delivery.py").exists()
    # The owner record sits next to the copies; the machine-wide marker is no longer written.
    owner = json.loads((runtime / ".chain-owner.json").read_text())
    assert (owner["installed_by"], owner["baseline"], owner["version"]) == ("plugin", str(ai.test_plugin), "1.14.0")
    assert owner["previous"] == before
    assert not (ai._user_notice().os_data_dir() / "main-chain.json").exists()
    [record] = json.loads((_core(ai).os_data_dir() / "installs.json").read_text())
    assert (record["host"], record["kind"], record["config_dir"]) == ("cc", "plugin", str(ai.test_home / ".claude"))
    _next_run(ai, "s2")
    ai.main()
    assert capsys.readouterr().out == "", "healed: silent again"
    # A registered entry whose stub went missing is put back, and said so.
    (runtime / "session_bootstrap.py").unlink()
    _next_run(ai, "s3")
    ai.main()
    assert _line(capsys) == "[AI Team OS] 已自动同步 1 个落后的 hook 副本，即刻生效"
    assert (runtime / "session_bootstrap.py").read_bytes() == ai._hook_versions().stub_bytes()


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
def test_hooks_that_went_into_the_plugin_itself_are_said_to_wait_for_a_restart(ai, monkeypatch, capsys, tmp_path):
    """The user's linked settings.json is not written. Claude Code read the plugin's hooks before this start."""
    _versions(ai, monkeypatch, installed="1.14.0")
    (tmp_path / "dotfiles.json").write_text('{"theme": "dark"}', encoding="utf-8")
    (ai.test_home / ".claude" / "settings.json").symlink_to(tmp_path / "dotfiles.json")
    lines = []
    for session in ("s1", "s2"):
        _rebuild_plugin(ai, text=f"# rebuilt for {session}\n")
        _next_run(ai, session)
        ai.main()
        lines.append(_line(capsys))
    assert lines == ["[AI Team OS] v1.14.0 已装好，重启 Claude Code 后生效",
                     "[AI Team OS] 已自动同步 1 个落后的 hook 副本，即刻生效"]


@pytest.mark.parametrize("evidence", ["owner-record", "install-path-before-owner-records",
                                      "older-main-chain-record"])
def test_a_source_install_keeps_its_own_copies(ai, monkeypatch, capsys, evidence):
    """Ownership is hook_core.main_chain_owner's answer, the same rule as the orphan check."""
    _versions(ai, monkeypatch, installed="1.14.0")
    runtime = _converged(ai)
    if evidence == "owner-record":
        ai._hook_versions().write_owner(ai.test_home / ".claude", runtime, {
            "installed_by": "source", "baseline": "/somewhere/AI-company", "version": "1.14.0"})
    else:  # a chain installed before owner records: only the data directory says who
        (runtime / ".chain-owner.json").unlink()
        if evidence == "install-path-before-owner-records":
            (ai._user_notice().os_data_dir() / "install_path.txt").write_text("/somewhere/AI-company")
        else:
            (ai._user_notice().os_data_dir() / "main-chain.json").write_text('{"installed_by": "source"}')
    _rebuild_plugin(ai)  # the plugin's chain is ahead of this one
    before = _snapshot(ai.test_home / ".claude")
    ai.main()
    assert capsys.readouterr().out == ""
    assert _snapshot(ai.test_home / ".claude") == before, "the plugin wrote into a source install's chain"


def test_the_owner_record_outranks_the_machine_wide_install_path(ai, monkeypatch, capsys):
    """A source install elsewhere on the machine (install_path.txt) does not own this folder's plugin chain."""
    _versions(ai, monkeypatch, installed="1.14.0")
    runtime = _converged(ai)
    assert json.loads((runtime / ".chain-owner.json").read_text())["installed_by"] == "plugin"
    (ai._user_notice().os_data_dir() / "install_path.txt").write_text("/somewhere/AI-company")
    _rebuild_plugin(ai)
    ai.main()
    assert _line(capsys) == "[AI Team OS] 已自动同步 1 个落后的 hook 副本，即刻生效"
    status = _running(ai, runtime)
    assert (runtime / "versions" / status.name / "session_bootstrap.py").read_text() == "# rebuilt\n"


def test_a_failed_resync_is_recorded_not_claimed(ai, monkeypatch, capsys):
    _versions(ai, monkeypatch, installed="1.14.0")
    _converged(ai)
    _rebuild_plugin(ai)
    monkeypatch.setattr(ai, "_sync_main_chain", lambda core, owner="": 0)  # copy blocked (permissions)
    ai.main()
    assert capsys.readouterr().out == "", "no 'synced' line for a sync that did not happen"
    assert _state(ai)["sync_failed"]["files"] == ["session_bootstrap.py"]


def test_a_changed_version_folder_is_kept_and_the_sync_recorded_as_failed(ai, monkeypatch, capsys):
    """Design §3.11: a version folder never changes once written; one that did is left as it is, named."""
    _versions(ai, monkeypatch, installed="1.14.0")
    runtime = _converged(ai)
    name = _running(ai, runtime).name
    (runtime / "versions" / name / "session_bootstrap.py").write_text("# edited by hand\n")
    before = _snapshot(ai.test_home / ".claude")
    ai.main()
    assert capsys.readouterr().out == "", "no 'synced' line for a sync that did not happen"
    assert _snapshot(ai.test_home / ".claude") == before
    assert _state(ai)["sync_failed"]["files"] == [f"versions/{name}/session_bootstrap.py"]  # the paths, as files


def test_hooks_json_gives_pip_its_budget():
    manifest = json.loads((REPO_ROOT / "plugin/hooks/hooks.json").read_text(encoding="utf-8"))
    (timeout,) = [hook["timeout"] for group in manifest["hooks"]["SessionStart"] for hook in group["hooks"]
                  if "auto_install.py" in hook["command"]]
    spec = importlib.util.spec_from_file_location("ai_budget", REPO_ROOT / "plugin/hooks/auto_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert timeout == 300 and module.PIP_BUDGET_S < timeout
