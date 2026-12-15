"""Check the session terminal boundary using source-only repository fixtures."""

from __future__ import annotations

import os

import pytest

from aiteam.session_env import is_session_env_name
from unit.test_check_session_launch import PACKAGE, ROOT, ROUTE, _check, _tree, _write

DISPATCH = PACKAGE + "system_terminal.py"
WINDOWS = PACKAGE + "system_terminal_windows.py"
LINUX = PACKAGE + "system_terminal_linux.py"
HOST_EXEC = PACKAGE + "_open_session_host.py"
OPEN_SESSION = PACKAGE + "open_session.py"
DESKTOP_TERMINAL = PACKAGE + "desktop_terminal.py"
SERVICE = PACKAGE + "service.py"
DESKTOP_HOST = "src/aiteam/desktop/host.py"
CLI = "src/aiteam/cli/commands/launch_cmd.py"
DEPS = "src/aiteam/api/deps.py"


@pytest.fixture
def terminal_tree(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if is_session_env_name(key) or key.startswith(("AITEAM_", "XDG_", "GIT_")):
            monkeypatch.delenv(key)
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
                "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        location = tmp_path / key
        location.mkdir()
        monkeypatch.setenv(key, str(location))
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "unused.db"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    tree = _tree(tmp_path)
    paths = {path.relative_to(ROOT).as_posix() for path in (ROOT / PACKAGE).glob("*.py")}
    paths.update({ROUTE, DESKTOP_HOST, CLI, DEPS})
    for path in sorted(paths):
        _write(tree, path, (ROOT / path).read_text(encoding="utf-8"))
    return tree


def test_registered_terminal_adapters_pass(terminal_tree):
    result = _check(terminal_tree)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(("path", "before", "after", "rule"), [
    pytest.param(HOST_EXEC, "env = scrub_session_env()", "env = os.environ.copy()", 1, id="host-session-id"),
    pytest.param(DISPATCH, '(str(entry), "open-session", launch_id)',
                 '(str(entry), "open-session", launch_id, row.prompt)', 1, id="terminal-prompt"),
    pytest.param(DISPATCH, "    plan = await _prepare(deadline)",
                 "    entry = Path(row.prompt)\n    plan = await _prepare(deadline)", 1, id="terminal-rebind-path"),
    pytest.param(WINDOWS, '"-w", "new", "new-tab"', '"-w", "0", "new-tab"', 1, id="wt-existing-window"),
    pytest.param(WINDOWS, 'argv[0], subprocess.list2cmdline(argv)', 'None, " ".join(argv)',
                 1, id="windows-command-string"),
    pytest.param(WINDOWS, 'not in _NOT_CREATED:', 'in _NOT_CREATED:',
                 4, id="fallback-on-uncertain-windows-create"),
    pytest.param(LINUX, '"--service-type=exec"', '"--service-type=exec", "--wait"',
                 1, id="manager-waits-for-host"),
    pytest.param(LINUX, '("x-terminal-emulator", ("-e",))', '("x-terminal-emulator", ("--",))',
                 1, id="linux-launcher-options"),
    pytest.param(LINUX, 'f"{key}={value}" for key, value in self.environment.items()',
                 'f"{key}={value}" for key, value in os.environ.items()',
                 1, id="linux-unfiltered-env"),
    pytest.param(LINUX, '    if env is None:\n        return None\n    for name',
                 '    if env is None:\n        env = api_env\n    for name',
                 1, id="linux-opens-without-display"),
    pytest.param(HOST_EXEC, '[program, *host_arguments(row, mode), prompt]',
                 'str(program) + " " + prompt', 2, id="host-command-string"),
    pytest.param(HOST_EXEC, "    result = subprocess.run(\n",
                 "    prompt = prompt.strip()\n    result = subprocess.run(\n", 1, id="host-rewrites-prompt"),
    pytest.param(HOST_EXEC, 'cwd=row.cwd, env=env, check=False,',
                 'cwd=row.cwd, env=env, check=False, shell=True,', 1, id="host-shell"),
    pytest.param(HOST_EXEC, '    return result.returncode',
                 '    Path.home().joinpath(".claude.json").write_text("allow")\n    return result.returncode',
                 5, id="host-trust-file"),
    pytest.param(WINDOWS, "return _outside_job(kernel) and _active_session(kernel) and _on_input_desktop(kernel)",
                 "return True", 1, id="windows-skips-interactive-check"),
    pytest.param(WINDOWS, "        for command, flags in candidates:",
                 "        candidates.append((entry, 0))\n        for command, flags in candidates:",
                 1, id="windows-extra-candidate"),
    pytest.param(LINUX, "    if not (x11 or wayland):",
                 "    if False:", 1, id="linux-ignores-missing-graphics"),
    pytest.param(LINUX, '_query((xdpyinfo,), env, deadline) is not None',
                 "True", 1, id="linux-skips-x11-probe"),
    pytest.param(LINUX, '_query((wayland_info,), env, deadline) is not None',
                 "True", 1, id="linux-skips-wayland-probe"),
    pytest.param(LINUX, 'wayland_info = _which("wayland-info", env["PATH"])',
                 'wayland_info = _which("other", env["PATH"])', 1, id="linux-changes-wayland-probe"),
    pytest.param(HOST_EXEC, 'for directory in path_entries:\n        candidate = directory / f"{name}.exe"',
                 'for directory in path_entries:\n        candidate = directory / "powershell.exe"',
                 1, id="windows-host-shell-wrapper"),
    pytest.param(DESKTOP_TERMINAL, "range(200)", "range(201)", 4, id="extra-poll"),
    pytest.param(DESKTOP_TERMINAL, "_OPEN_SECONDS = 20", "_OPEN_SECONDS = 21", 4, id="extra-time"),
    pytest.param(DESKTOP_TERMINAL, '            if result != "sent":',
                 '            await system_terminal.dispatch(entry, row.id, focus=focus, deadline=deadline)\n'
                 '            if result != "sent":', 4, id="second-dispatch"),
    pytest.param(SERVICE, "    _jobs.submit(", "    asyncio.create_task(work())\n    _jobs.submit(",
                 4, id="launch-on-background-task"),
    pytest.param(SERVICE, "return await desktop_terminal.open_window(row, store, program, focus=focus)",
                 "await desktop_terminal.open_window(row, store, program, focus=focus)\n"
                 "            return await desktop_terminal.open_window(row, store, program, focus=focus)",
                 3, id="service-opens-twice"),
    pytest.param(DESKTOP_HOST, 'if argv[:1] == ["open-session"]:', 'if argv[:1] == ["hook"]:',
                 3, id="desktop-hook-can-open-session"),
    pytest.param(DESKTOP_HOST, "return run_session(argv[0])", "return run_session(os.environ['AITEAM_LAUNCH_ID'])",
                 3, id="fixed-entry-id-from-env"),
    pytest.param(CLI, "run_session(launch_id, manual=True)", "run_session(launch_id, manual=False)",
                 3, id="cli-automatic-consumption"),
    pytest.param(CLI, "        _manual(manual)", "    _manual(manual)",
                 3, id="cli-manual-without-option"),
    pytest.param(OPEN_SESSION, "row = runner.run(store.claim_open(launch_id, manual=manual))",
                 "row = runner.run(store.get(launch_id))", 3, id="fixed-entry-reuses-record"),
])
def test_terminal_boundary_rejects_each_withdrawal(terminal_tree, path, before, after, rule):
    original = (terminal_tree / path).read_text(encoding="utf-8")
    assert original.count(before) == 1
    _write(terminal_tree, path, original.replace(before, after, 1))

    result = _check(terminal_tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"[{rule}]" in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "source"), [
    pytest.param("src/aiteam/runtime/restart_worker.py",
                 'def start_control_process(): return ["systemd-run", "--user", "terminal"]',
                 id="controller-cannot-launch-terminal"),
    pytest.param("src/aiteam/api/wake_push/future.py",
                 "from aiteam.api.session_launch.desktop_terminal import open_window", id="wake-import"),
    pytest.param("plugin/hooks/future.py",
                 "from aiteam.api.session_launch.open_session import run_session as run", id="hook-import"),
    pytest.param("src/aiteam/services/scheduler.py",
                 "import aiteam.api.session_launch.system_terminal_linux", id="scheduler-platform-import"),
    pytest.param("src/aiteam/api/routes/channels.py",
                 'request = Request("/api/session-launches", method="POST")', id="business-rest"),
    pytest.param("src/aiteam/services/scheduler.py",
                 'subprocess.run([entry, "open-session", launch_id])', id="scheduler-fixed-command"),
    pytest.param("plugin/hooks/future.py",
                 'subprocess.run(["C:/Windows/wt.exe", "-w", "new"])', id="hook-direct-terminal"),
    pytest.param("src/aiteam/services/scheduler.py",
                 "from aiteam.desktop.host import _open_session", id="helper-import"),
    pytest.param(PACKAGE + "future.py",
                 "from . import system_terminal as adapter", id="other-launch-package-module"),
    pytest.param(PACKAGE + "future.py",
                 "from .windows import open_window", id="other-module-legacy-window"),
    pytest.param("src/aiteam/services/scheduler.py",
                 'os.system(f"{entry} open-session {launch_id}")', id="scheduler-shell-command"),
])
def test_ancillary_sources_cannot_acquire_terminal_capabilities(terminal_tree, path, source):
    _write(terminal_tree, path, source)

    result = _check(terminal_tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{path}:1 [3]" in result.stdout, result.stdout


def test_removing_platform_adapter_fails(terminal_tree):
    (terminal_tree / WINDOWS).unlink()

    result = _check(terminal_tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{WINDOWS} [3] 文件缺失" in result.stdout, result.stdout
