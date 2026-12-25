"""Exercise the window boundary with isolated stand-ins for every executable."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from child_processes import child_environment
from testlib import UNHURRIED_S

from aiteam import paths
from aiteam.api.session_launch import windows
from aiteam.types import SessionLaunch

ZSH = Path("/bin/zsh")


def executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o700)
    return path


@pytest.fixture(autouse=True)
def isolate_lookup(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("test tried the real executable search")

    lookups = (windows.executables.find, windows.executables.find_codex)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setattr(windows.executables, "find", forbidden)
    monkeypatch.setattr(windows.executables, "find_codex", forbidden)
    monkeypatch.setattr(windows, "_find_open", forbidden)
    monkeypatch.setattr(windows, "_has_graphical_session", forbidden)
    monkeypatch.setattr(windows, "_login_shell", forbidden)
    return lookups


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_no_daemon", [True, False])
@pytest.mark.parametrize("unrelated_file", [False, True])
async def test_linux_returns_manual_command_with_the_exact_first_prompt(
    tmp_path, monkeypatch, supports_no_daemon, unrelated_file,
):
    # Given a registered Linux project, chosen Codex account and shell-sensitive text
    monkeypatch.setattr(windows.sys, "platform", "linux")
    cwd = (tmp_path / "project's 入口").resolve()
    cwd.mkdir()
    account = tmp_path / "account's 目录"
    account.mkdir()
    folder = tmp_path / "launch's 目录"
    folder.mkdir(mode=0o700)
    prompt = "【经 AI Team OS 拉起】\n--first '$()' `echo hello`\t\n末尾\n\n"
    (folder / "prompt.txt").write_text(prompt, encoding="utf-8")
    unrelated = folder / "other-file"
    if unrelated_file:
        unrelated.write_text("preserve", encoding="utf-8")
    observed = tmp_path / "host.json"
    help_text = "--no-daemon    Run in the foreground" if supports_no_daemon else "--version    Show version"
    codex = executable(tmp_path / "chosen codex", f"""\
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ['--help']:
    print({help_text!r})
    print('--remote <URL>  unix://PATH')
else:
    assert 'app-server' not in sys.argv
    observation = [sys.argv[1:], os.getcwd(), os.environ['CODEX_HOME'], os.environ['AITEAM_LAUNCH_ID']]
    Path({str(observed)!r}).write_text(json.dumps(observation))
""")
    searched = []

    def find_codex(home):
        searched.append(home)
        return codex

    monkeypatch.setattr(windows.executables, "find_codex", find_codex)
    row = SessionLaunch(host="codex", cwd=str(cwd), project_id="project", prompt=prompt,
                        account_dir=str(account), model="test/model")

    # When a caller asks to open automatically
    result = await windows.open_window(row, folder, focus=False)

    # Then the returned command runs the chosen host with one exact prompt argument
    assert result.status == "manual"
    assert result.actual_where == "manual"
    assert result.detail["fallback_reason"] == "terminal_unavailable"
    assert searched == [account]
    command = result.detail["command"]
    assert shlex.split(command) == ["sh", str(folder / "terminal.command")]
    assert (folder / "terminal.command").stat().st_mode & 0o777 == 0o700
    assert not observed.exists()
    subprocess.run(["/bin/sh", "-c", command], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, check=True)
    args = ["-m", "test/model", prompt]
    if supports_no_daemon:
        args.insert(0, "--no-daemon")
    assert json.loads(observed.read_bytes()) == [args, str(cwd), str(account), row.id]
    if unrelated_file:
        assert list(folder.iterdir()) == [unrelated]
        assert unrelated.read_text(encoding="utf-8") == "preserve"
    else:
        assert not folder.exists()


def configure_mac(monkeypatch, *, shell="bash", opener=None, graphical=True):
    monkeypatch.setattr(windows.sys, "platform", "darwin")
    monkeypatch.setattr(windows, "_login_shell", lambda: shell)
    monkeypatch.setattr(windows, "_find_open", lambda: opener)
    monkeypatch.setattr(windows, "_has_graphical_session", lambda: graphical)


def install_standin(monkeypatch, *, orca=None, claude=None):
    def find(name, **kwargs):
        if name == "orca":
            return orca
        if name == "claude":
            return claude
        raise AssertionError(f"unexpected executable search: {name}")

    monkeypatch.setattr(windows.executables, "find", find)


def make_launch(tmp_path, *, host="codex", **fields):
    cwd = (tmp_path / "repo").resolve()
    cwd.mkdir()
    folder = tmp_path / "launch"
    folder.mkdir(mode=0o700)
    prompt = "【经 AI Team OS 拉起】\n--first '$(touch should-not-run)' `false`\t\n最后一行\n\n"
    (folder / "prompt.txt").write_text(prompt, encoding="utf-8")
    row = SessionLaunch(host=host, cwd=str(cwd), project_id="project", prompt=prompt, **fields)
    return row, folder


def make_orca(tmp_path, *, repos=(), expected_repo=None, mode="opened", delays=(0, 0), reply=None):
    if reply is None:
        # Orca 1.4.293's terminal.create RPC wraps the created terminal inside result.
        reply = {"ok": True, "result": {"terminal": {
            "handle": "terminal-handle", "tabId": "tab-7", "surface": "visible",
        }}}
    trace = tmp_path / "orca.jsonl"
    fake = executable(tmp_path / "orca", f"""\
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
with Path({str(trace)!r}).open('a') as log:
    log.write(json.dumps([args, dict(os.environ)]) + '\\n')
assert not sys.stdin.read()
mode = {mode!r}
if args == ['status', '--json']:
    time.sleep({delays[0]!r})
    result = {{'app': {{'running': mode != 'stopped'}}, 'runtime': {{'reachable': True}}}}
    print(json.dumps({{'ok': True, 'result': result}}))
elif args == ['repo', 'list', '--json']:
    time.sleep({delays[1]!r})
    print(json.dumps({{'ok': True, 'result': {{'repos': [{{'path': p}} for p in {list(map(str, repos))!r}]}}}}))
else:
    assert args[:3] == ['terminal', 'create', '--worktree'], args
    if args[3] not in {{'path:' + p for p in {list(map(str, repos))!r}}}:
        print(json.dumps({{'ok': False, 'error': {{'code': 'selector_not_found'}}}}))
        sys.exit(1)
    assert args[3] == {f'path:{expected_repo}'!r}, args
    assert args[4] == '--title' and args[6] == '--command', args
    assert args[8:] in [['--json'], ['--json', '--focus']], args
    if mode == 'timeout':
        time.sleep(30)
    if mode == 'bad_reply':
        print('response truncated')
    elif mode == 'failed':
        print('debug\\x1b\\0\\n' + 'x' * 250, file=sys.stderr)
        sys.exit(1)
    else:
        print(json.dumps({reply!r}))
""")
    return fake, trace


def record_processes(monkeypatch):
    processes = []

    async def record_spawn(*argv, **kwargs):
        process = await spawn(*argv, **kwargs)
        processes.append(process)
        return process

    spawn = windows.asyncio.create_subprocess_exec
    monkeypatch.setattr(windows.asyncio, "create_subprocess_exec", record_spawn)
    return processes


def trace_rows(trace: Path):
    return [json.loads(line) for line in trace.read_text().splitlines()]


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [
    "manual", "terminal", "orca-bash",
    pytest.param("orca-zsh", marks=pytest.mark.skipif(
        not ZSH.is_file(), reason="Orca's interactive zsh login shell requires zsh",
    )),
])
@pytest.mark.parametrize("case", ["connected", "backend_failed", "tui_failed"])
async def test_explicit_codex_window_owns_one_private_backend(
    tmp_path, monkeypatch, place, case,
):
    # Given a Codex that supports Unix transport and an explicit OS launch
    account = tmp_path / "selected account"
    account.mkdir()
    where = {"manual": "auto", "terminal": "terminal"}.get(place, "orca")
    row, folder = make_launch(tmp_path, where=where, account_dir=str(account), model="test/model")
    trace = tmp_path / "codex.jsonl"
    socket_path = Path(f"/tmp/aiteam-codex-{os.getuid()}-{row.id}/s")
    endpoint = f"unix://{socket_path}"
    codex = executable(tmp_path / "codex", f"""\
import json, os, signal, socket, stat, sys
from pathlib import Path

args = sys.argv[1:]
wrapped = os.environ.get('ORCA_TEST_WRAPPER') == '1'
assert wrapped == {where == 'orca'!r}
identity = args[:1] == ['-c']
if identity:
    assert args[1] == "shell_environment_policy.set.ORCA_TEST='pane'"
    args = args[2:]
if args[:1] == ['--no-daemon'] and len(args) > 1:
    if '--remote' in args:
        sys.exit(2)
    if 'app-server' in args or '--help' in args:
        args = args[1:]
if args == ['--help']:
    print('  --no-daemon\\n  --remote <URL>  unix://PATH')
    sys.exit(0)
if args == ['app-server', '--help']:
    print('  --listen <URL>  unix://PATH')
    sys.exit(0)

home = os.environ.get('CODEX_HOME')
launch_id = os.environ.get('AITEAM_LAUNCH_ID')
record = [args, os.getcwd(), home, launch_id, os.getpid()]
with Path({str(trace)!r}).open('a') as log:
    log.write(json.dumps(record) + '\\n')

if args == ['app-server', '--listen', {endpoint!r}]:
    assert identity == wrapped
    if {case!r} == 'backend_failed':
        sys.exit(74)
    assert os.environ['CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED'] == '1'
    path = Path({str(socket_path)!r})
    assert path.parent.stat().st_uid == os.getuid()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # Native Codex publishes the control socket through a short rendezvous symlink.
    physical = path.with_name('physical')
    def stop(*args):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(physical))
            physical.chmod(0o600)
            listener.listen()
            path.symlink_to(physical)
            with listener.accept()[0] as client:
                client.sendall(launch_id.encode())
            signal.pause()
    finally:
        path.unlink(missing_ok=True)
        physical.unlink(missing_ok=True)
    sys.exit(0)
if '--remote' in args:
    assert not identity
    assert args[:4] == ['--remote', {endpoint!r}, '-C', {row.cwd!r}]
    with socket.socket(socket.AF_UNIX) as client:
        client.connect({str(socket_path)!r})
        assert client.recv(100).decode() == launch_id
    sys.exit(125 if {case!r} == 'tui_failed' else 0)
""")
    environment = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin", "CODEX_HOME": "shell-account"}
    if where == "orca":
        configure_mac(monkeypatch, shell=place.removeprefix("orca-"))
        project = Path(row.cwd)
        orca, calls = make_orca(tmp_path, repos=[project], expected_repo=project)
        install_standin(monkeypatch, orca=orca)
    else:
        opened = tmp_path / "opened"
        opener = executable(tmp_path / "open", f"""\
from pathlib import Path
import sys
assert sys.argv[1:4] == ['-a', 'Terminal', '-g']
Path({str(opened)!r}).write_text(sys.argv[4])
""")
        configure_mac(monkeypatch, opener=opener, graphical=place == "terminal")
        monkeypatch.setattr(windows, "_find_orca", lambda: None)
        monkeypatch.setattr(windows.executables, "find_codex", lambda home: codex)

    # When the command is actually run in its destination shell
    result = await windows.open_window(row, folder, focus=False)
    assert not trace.exists()
    if where == "orca":
        assert result.status == "opened"
        # An older wrapper injects --no-daemon even for --remote, unless its isolate
        # switch is set. It still owns binary resolution for all three call shapes.
        wrapper = """set -m
codex() {
    if [ "${ORCA_CODEX_ISOLATE:-1}" != 0 ]; then
        set -- -c "shell_environment_policy.set.ORCA_TEST='pane'" --no-daemon "$@"
    fi
    ORCA_TEST_WRAPPER=1 command codex "$@"
}
"""
        command = wrapper + trace_rows(calls)[-1][0][7] + """
aiteam_test_rc=$?
[ "$CODEX_HOME" = shell-account ] || exit 99
[ -z "${AITEAM_LAUNCH_ID:-}" ] || exit 99
exit "$aiteam_test_rc"
"""
        assert len(trace_rows(calls)) == 3
        argv = ["/bin/bash", "--noprofile", "--norc", "-c", command]
        if place == "orca-zsh":
            zsh = [str(ZSH), "-fi", "-c", command]
            if os.uname().sysname == "Darwin":
                argv = ["/usr/bin/script", "-q", "/dev/null", *zsh]
            else:
                argv = ["/usr/bin/script", "-q", "-e", "-c", shlex.join(zsh), "/dev/null"]
    else:
        script = folder / "terminal.command"
        if place == "terminal":
            assert result.status == "opened"
            assert opened.read_text() == str(script)
            argv = [str(script)]
        else:
            assert result.status == "manual"
            argv = shlex.split(result.detail["command"])
            assert argv == ["sh", str(script)]
        if os.uname().sysname != "Darwin":
            # These calls emulate macOS, where /bin/sh uses Bash job control.
            assert script.read_bytes().startswith(b"#!/bin/sh\n")
            argv = ["/bin/bash", "--posix", str(script)]
    completed = subprocess.run(argv, cwd=row.cwd, env=environment,
                               stdin=subprocess.DEVNULL, timeout=15)
    assert completed.returncode == (125 if case == "tui_failed" else 0)

    # Then the same account, cwd, prompt and first-turn marker cross both processes
    # and the private endpoint disappears when the window's TUI invocation ends.
    backend, tui = trace_rows(trace)
    assert backend[:4] == [["app-server", "--listen", endpoint], row.cwd, str(account), row.id]
    flags = ["--no-daemon"] if case == "backend_failed" else ["--remote", endpoint, "-C", row.cwd]
    assert tui[:4] == [[*flags, "-m", row.model, row.prompt], row.cwd, str(account), row.id]
    assert not socket_path.parent.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(backend[-1], 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("host,shell", [
    ("codex", "/bin/bash"),
    pytest.param("claude_code", str(ZSH), marks=pytest.mark.skipif(
        not ZSH.is_file(), reason="zsh is not installed",
    )),
])
async def test_orca_opens_in_longest_registered_project_via_the_shell_function(
    tmp_path, monkeypatch, host, shell,
):
    # Given a nested registered project, an independent account, and an unsafe API environment
    account = tmp_path / "an account"
    account.mkdir()
    row, folder = make_launch(
        tmp_path, host=host, account_dir=str(account), model="--shaped-like-a-flag",
        session_id="12345678-1234-1234-1234-123456789abc" if host == "claude_code" else None,
    )
    project = Path(row.cwd) / "registered project"
    cwd = project / "child"
    cwd.mkdir(parents=True)
    row.cwd = str(cwd)
    orca, trace = make_orca(tmp_path, repos=(project.parent, project), expected_repo=project)
    install_standin(monkeypatch, orca=orca)
    configure_mac(monkeypatch, shell=Path(shell).name)
    dropped = ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE", "CODEX_THREAD_ID", "CODEX_HOME",
               "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_MESSAGING_TOKEN", "HTTPS_PROXY", "FUTURE_NEW_CREDENTIAL")
    unsafe_environment = dict.fromkeys(dropped, "marker")
    unsafe_environment.update(HOME=str(tmp_path), PATH=str(tmp_path), LC_ALL="C")
    monkeypatch.setattr(windows, "os", SimpleNamespace(
        environ=unsafe_environment, path=os.path, pathsep=os.pathsep,
    ))

    spawned_environments = []
    spawn = windows.asyncio.create_subprocess_exec

    async def record_spawn(*argv, **kwargs):
        spawned_environments.append(kwargs["env"])
        return await spawn(*argv, **kwargs)

    monkeypatch.setattr(windows.asyncio, "create_subprocess_exec", record_spawn)

    # When opening with Orca
    result = await windows.open_window(row, folder, focus=True)

    # Then only one terminal is created, argv omits the prompt, and the child environment is clean
    assert (result.status, result.actual_where, result.detail) == (
        "opened", "orca", {"handle": "terminal-handle", "tabId": "tab-7", "surface": "visible"},
    )
    calls = trace_rows(trace)
    assert len(calls) == 3
    assert [argv[:2] for argv, _ in calls] == [
        ["status", "--json"], ["repo", "list"], ["terminal", "create"],
    ]
    argv, _ = calls[-1]
    assert argv[-1] == "--focus"
    assert row.prompt not in argv[7]
    assert "\n" not in argv[7]
    assert len(spawned_environments) == len(calls)
    allowed = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "TMPDIR"}
    for environment in spawned_environments:
        assert set(environment) <= allowed | {name for name in environment if name.startswith("LC_")}
        assert environment["HOME"] == str(tmp_path)
        assert environment["LC_ALL"] == "C"
        assert str(tmp_path) not in environment["PATH"].split(":")
    # macOS CPython creates an encoding variable during interpreter startup, and the test run
    # marks every process a test starts (tests/child_processes.py).
    added_variables = {"__CF_USER_TEXT_ENCODING"} if os.uname().sysname == "Darwin" else set()
    added_variables |= set(child_environment({}))
    for _, environment in calls:
        locale_variables = {name for name in environment if name.startswith("LC_")}
        assert set(environment) <= allowed | locale_variables | added_variables
        assert environment["HOME"] == str(tmp_path)
        assert environment["LC_ALL"] == "C"
    assert folder.is_dir()
    assert not (folder / "terminal.command").exists()

    # Execute only against shell functions defined here. A bare missing function must fail.
    observed = tmp_path / "wrapped.json"
    recorder = executable(tmp_path / "record-function", f"""\
import json, os, sys
from pathlib import Path
observed = {{key: os.environ.get(key) for key in ['AITEAM_LAUNCH_ID', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR']}}
Path({str(observed)!r}).write_text(json.dumps([sys.argv[1:], os.getcwd(), observed]))
""")
    quoted = shlex.quote(str(recorder))
    source = f'codex() {{ {quoted} codex "$@"; }}\nclaude() {{ {quoted} claude "$@"; }}\n'
    flags = ["--noprofile", "--norc"] if shell.endswith("bash") else ["-f"]
    for name in ("codex", "claude"):
        executable(tmp_path / name, "raise AssertionError('the shell function was bypassed')")
    subprocess.run([shell, *flags, "-c", source + argv[7]], cwd=project,
                   env={"HOME": str(tmp_path), "PATH": str(tmp_path)}, check=True)
    if host == "codex":
        expected_args = ["codex", "-m=--shaped-like-a-flag", row.prompt]
        expected_env = {"AITEAM_LAUNCH_ID": row.id, "CODEX_HOME": str(account), "CLAUDE_CONFIG_DIR": None}
    else:
        expected_args = ["claude", "--session-id", row.session_id, "--model=--shaped-like-a-flag", row.prompt]
        expected_env = {"AITEAM_LAUNCH_ID": None, "CODEX_HOME": None, "CLAUDE_CONFIG_DIR": str(account)}
    assert json.loads(observed.read_bytes()) == [expected_args, str(cwd), expected_env]
    assert not (cwd / "should-not-run").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("result,detail", [
    pytest.param(
        {"terminal": {"handle": "term-1", "tabId": "tab-7", "surface": "background"}},
        {"handle": "term-1", "tabId": "tab-7", "surface": "background"}, id="background-pty",
    ),
    pytest.param(
        {"terminal": {"handle": "term-1", "surface": "background", "warning": "private response text"}},
        {"handle": "term-1", "surface": "background"}, id="background-handle-only",
    ),
    pytest.param(
        {"terminal": {"handle": "term-1", "tabId": 17, "surface": "visible"}},
        {"handle": "term-1", "surface": "visible"}, id="visible-invalid-optional-tab-id",
    ),
    pytest.param(
        {"handle": "term-1", "tabId": "tab-7"}, {"handle": "term-1", "tabId": "tab-7"}, id="legacy",
    ),
])
async def test_orca_accepts_a_created_terminal_without_requiring_a_tab_id(tmp_path, monkeypatch, result, detail):
    # Given an Orca create receipt with a handle, with or without a visible tab
    row, folder = make_launch(tmp_path)
    project = Path(row.cwd)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project, reply={"ok": True, "result": result})
    install_standin(monkeypatch, orca=orca)
    configure_mac(monkeypatch)

    # When the user requests a launch without switching focus
    outcome = await windows.open_window(row, folder, focus=False)

    # Then the terminal is recorded as created and its known presentation is preserved
    assert (outcome.status, outcome.actual_where, outcome.reason, outcome.detail) == ("opened", "orca", "", detail)
    calls = [argv for argv, _ in trace_rows(trace)]
    assert [argv[:2] for argv in calls] == [["status", "--json"], ["repo", "list"], ["terminal", "create"]]
    assert "--focus" not in calls[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,field", [
    pytest.param({"ok": True, "result": "private response text"}, "result", id="invalid-result"),
    pytest.param(
        {"ok": True, "result": {"terminal": "private response text"}}, "result.terminal", id="invalid-terminal",
    ),
    pytest.param(
        {"ok": True, "result": {"terminal": {"tabId": "private response text", "surface": "visible"}}},
        "result.terminal.handle", id="missing-handle",
    ),
])
async def test_unreadable_orca_receipt_names_the_field_without_quoting_the_reply(tmp_path, monkeypatch, reply, field):
    # Given a success envelope with an unreadable terminal or result field
    row, folder = make_launch(tmp_path)
    project = Path(row.cwd)
    orca, _ = make_orca(tmp_path, repos=(project,), expected_repo=project, reply=reply)
    install_standin(monkeypatch, orca=orca)
    configure_mac(monkeypatch)

    # When the user asks Orca to launch a terminal
    outcome = await windows.open_window(row, folder, focus=False)

    # Then the receipt identifies the unreadable field and includes no reply values
    assert (outcome.status, outcome.actual_where, outcome.reason) == ("unknown", "orca", "orca_reply_invalid")
    assert outcome.detail == {"reply_field": field}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,reason", [
    ("stopped", "orca_not_running"),
    ("unregistered", "orca_dir_unregistered"),
])
@pytest.mark.parametrize("where", ["auto", "orca"])
async def test_only_auto_falls_back_before_creating_a_window(tmp_path, monkeypatch, mode, reason, where):
    # Given Orca cannot open this project and Terminal is available
    row, folder = make_launch(
        tmp_path, host="claude_code", where=where, session_id="12345678-1234-1234-1234-123456789abc",
    )
    orca, trace = make_orca(tmp_path, mode=mode)
    opened = tmp_path / "terminal.json"
    opener = executable(tmp_path / "open", f"""\
import json, os, sys
from pathlib import Path
assert not sys.stdin.read()
assert sys.argv[1:4] == ['-a', 'Terminal', '-g']
assert Path(sys.argv[4]).is_file()
Path({str(opened)!r}).write_text(json.dumps([sys.argv[1:], dict(os.environ)]))
""")
    claude = executable(tmp_path / "claude", "raise AssertionError('the API ran the host')")
    configure_mac(monkeypatch, opener=opener)
    install_standin(monkeypatch, orca=orca, claude=claude)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "must-stay-in-the-API")

    # When opening automatically or explicitly in Orca
    result = await windows.open_window(row, folder, focus=False)

    # Then auto opens Terminal with a reason, while explicit Orca fails without opening anything
    assert all(argv[:2] != ["terminal", "create"] for argv, _ in trace_rows(trace))
    if where == "auto":
        assert (result.status, result.actual_where) == ("opened", "terminal")
        assert result.detail == {"fallback_reason": reason}
        argv, environment = json.loads(opened.read_bytes())
        assert argv == ["-a", "Terminal", "-g", str(folder / "terminal.command")]
        assert "CLAUDE_CONFIG_DIR" not in environment
    else:
        assert (result.status, result.actual_where, result.reason) == ("failed", None, reason)
        assert not opened.exists()
        assert not (folder / "terminal.command").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,status,reason", [
    ("timeout", "unknown", "open_timeout"),
    ("bad_reply", "unknown", "orca_reply_invalid"),
    ("failed", "failed", "open_failed"),
])
async def test_no_second_window_after_orca_create_starts(tmp_path, monkeypatch, mode, status, reason):
    row, folder = make_launch(tmp_path)
    project = Path(row.cwd)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project, mode=mode)
    install_standin(monkeypatch, orca=orca)
    configure_mac(monkeypatch)
    monkeypatch.setattr(windows, "_OPEN_TIMEOUT", 1.5)

    def second_window():
        pytest.fail("tried the terminal after starting Orca create")

    monkeypatch.setattr(windows, "_find_open", second_window)
    result = await windows.open_window(row, folder, focus=False)

    assert (result.status, result.actual_where, result.reason) == (status, "orca", reason)
    calls = trace_rows(trace)
    assert len(calls) == 3
    assert calls[-1][0][:2] == ["terminal", "create"]
    assert calls[-1][0][-1] == "--json"
    assert "cd --" not in calls[-1][0][7]
    if mode == "failed":
        excerpt = result.detail["stderr"]
        assert len(excerpt) == 200
        assert all(char.isprintable() for char in excerpt)
    elif mode == "bad_reply":
        assert result.detail == {"reply_field": "ok"}


@pytest.mark.asyncio
async def test_windows_is_unavailable_without_looking_up_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(windows.sys, "platform", "win32")
    row, folder = make_launch(tmp_path)

    outcome = await windows.open_window(row, folder, focus=False)

    assert (outcome.status, outcome.reason) == ("failed", "platform_unsupported")
    assert not (folder / "terminal.command").exists()
    assert await windows.availability() == dict.fromkeys(
        ("orca", "terminal", "manual"), "platform_unsupported",
    )


@pytest.mark.asyncio
async def test_orca_does_not_type_paths_that_require_extra_quoting(tmp_path, monkeypatch):
    account = tmp_path / "user's account"
    account.mkdir()
    row, folder = make_launch(tmp_path, where="orca", account_dir=str(account))
    project = Path(row.cwd)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project)
    configure_mac(monkeypatch)
    install_standin(monkeypatch, orca=orca)

    outcome = await windows.open_window(row, folder, focus=False)

    assert (outcome.status, outcome.reason) == ("failed", "path_unquotable")
    assert [argv for argv, _ in trace_rows(trace)] == [["status", "--json"], ["repo", "list", "--json"]]


@pytest.mark.asyncio
async def test_macos_without_graphics_returns_a_manual_command(tmp_path, monkeypatch):
    row, folder = make_launch(tmp_path)
    orca, trace = make_orca(tmp_path, mode="stopped")
    opener = executable(tmp_path / "open", "raise AssertionError('no graphical session')")
    host = executable(tmp_path / "codex", "raise AssertionError('the API ran the host')")
    configure_mac(monkeypatch, opener=opener, graphical=False)
    install_standin(monkeypatch, orca=orca)
    homes = []

    def find_codex(home):
        homes.append(home)
        return host

    monkeypatch.setattr(windows.executables, "find_codex", find_codex)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "wrong-account"))

    result = await windows.open_window(row, folder, focus=True)

    assert (result.status, result.actual_where) == ("manual", "manual")
    assert result.detail["fallback_reason"] == "orca_not_running"
    assert result.detail["terminal_reason"] == "terminal_unavailable"
    assert shlex.split(result.detail["command"]) == ["sh", str(folder / "terminal.command")]
    assert homes == [Path(paths.CODEX_DEFAULT_HOME).expanduser()]
    assert [argv for argv, _ in trace_rows(trace)] == [["status", "--json"]]
    assert await windows.availability() == {
        "orca": "orca_not_running", "terminal": "terminal_unavailable", "manual": None,
    }


@pytest.mark.asyncio
async def test_two_slow_orca_probes_leave_time_to_create(tmp_path, monkeypatch):
    row, folder = make_launch(tmp_path, where="orca")
    project = Path(row.cwd)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project, delays=(3.3, 3.3))
    configure_mac(monkeypatch)
    install_standin(monkeypatch, orca=orca)

    result = await windows.open_window(row, folder, focus=False)

    assert (result.status, result.actual_where) == ("opened", "orca")
    calls = [argv for argv, _ in trace_rows(trace)]
    assert len(calls) == 3
    assert calls[:2] == [["status", "--json"], ["repo", "list", "--json"]]
    assert calls[2][:2] == ["terminal", "create"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["auto", "orca"])
@pytest.mark.parametrize("stage", ["status", "repo"])
async def test_orca_probe_timeout_stops_before_create_or_fallback(tmp_path, monkeypatch, where, stage):
    row, folder = make_launch(tmp_path, where=where)
    project = Path(row.cwd)
    delays = (30, 0) if stage == "status" else (1.5, 1.5)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project, delays=delays)
    configure_mac(monkeypatch)
    install_standin(monkeypatch, orca=orca)
    monkeypatch.setattr(windows, "_PROBE_TIMEOUT", 2.6)

    def forbidden_terminal():
        pytest.fail("tried Terminal after an Orca probe timed out")

    monkeypatch.setattr(windows, "_find_open", forbidden_terminal)
    processes = record_processes(monkeypatch)

    result = await windows.open_window(row, folder, focus=False)

    assert (result.status, result.reason, result.actual_where) == ("failed", "orca_probe_timeout", None)
    expected = [["status", "--json"]]
    if stage == "repo":
        expected.append(["repo", "list", "--json"])
    assert [argv for argv, _ in trace_rows(trace)] == expected
    assert not (folder / "terminal.command").exists()
    assert await asyncio.wait_for(processes[-1].wait(), timeout=UNHURRIED_S) < 0


@pytest.mark.asyncio
async def test_availability_reports_orca_probe_timeout(tmp_path, monkeypatch):
    orca, _ = make_orca(tmp_path, delays=(30, 0))
    configure_mac(monkeypatch)
    install_standin(monkeypatch, orca=orca)
    monkeypatch.setattr(windows, "_PROBE_TIMEOUT", 1)

    result = await windows.availability()

    assert result["orca"] == "orca_probe_timeout"


@pytest.mark.asyncio
async def test_overall_timeout_after_create_kills_the_child_without_fallback(tmp_path, monkeypatch):
    row, folder = make_launch(tmp_path)
    project = Path(row.cwd)
    orca, trace = make_orca(tmp_path, repos=(project,), expected_repo=project, mode="timeout")
    configure_mac(monkeypatch)
    install_standin(monkeypatch, orca=orca)
    monkeypatch.setattr(windows, "_TOTAL_TIMEOUT", 2)
    processes = record_processes(monkeypatch)

    result = await asyncio.wait_for(windows.open_window(row, folder, focus=False), timeout=2.5)

    assert (result.status, result.reason) == ("unknown", "open_timeout")
    calls = [argv for argv, _ in trace_rows(trace)]
    assert len(calls) == 3
    assert calls[:2] == [["status", "--json"], ["repo", "list", "--json"]]
    assert calls[2][:2] == ["terminal", "create"]
    assert await asyncio.wait_for(processes[-1].wait(), timeout=UNHURRIED_S) < 0
    assert not (folder / "terminal.command").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["terminal", "manual"])
@pytest.mark.parametrize("use_path", [True, False])
async def test_interactive_codex_prefers_path_before_bundled_cli(
    tmp_path, monkeypatch, isolate_lookup, window, use_path,
):
    account = tmp_path / "selected-account"
    account.mkdir()
    row, folder = make_launch(
        tmp_path, where="terminal" if window == "terminal" else "auto", account_dir=str(account),
    )
    observed = tmp_path / "started-cli"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    app_dir = tmp_path / "Applications" / "ChatGPT.app"
    app_dir.mkdir(parents=True)

    def host(path, label):
        return executable(path, f"""\
from pathlib import Path
import json, os, sys
if sys.argv[1:] != ['--help']:
    Path({str(observed)!r}).write_text(json.dumps([{label!r}, os.environ['CODEX_HOME']]))
""")

    bundled = host(app_dir / "codex", "bundle")
    cli = host(bin_dir / "codex", "PATH")
    if not use_path:
        cli.chmod(0o600)

    # Confine both executable lookups to the temporary PATH, bundle and account.
    shared_find, shared_find_codex = isolate_lookup
    searched_homes = []

    def find_codex(home):
        searched_homes.append(home)
        return shared_find_codex(home)

    monkeypatch.setattr(windows.executables, "find", shared_find)
    monkeypatch.setattr(windows.executables, "find_codex", find_codex)
    monkeypatch.setattr(windows.executables, "CODEX_APPLICATION_DIRS", (str(app_dir.parent),))
    monkeypatch.setattr(windows.executables, "CODEX_DESKTOP_LAYOUTS", (bundled.name,))
    monkeypatch.setattr(windows.executables, "PATH_EXTRA_DIRS", ())
    monkeypatch.setattr(windows, "_find_orca", lambda: None)
    monkeypatch.delenv(windows.executables.CODEX_ENV, raising=False)
    monkeypatch.setenv("PATH", str(bin_dir))
    if window == "terminal":
        opened = tmp_path / "terminal-request"
        opener = executable(tmp_path / "open", f"""\
from pathlib import Path
import sys
Path({str(opened)!r}).write_text(sys.argv[-1])
""")
        configure_mac(monkeypatch, opener=opener)
    else:
        configure_mac(monkeypatch, graphical=False)

    result = await windows.open_window(row, folder, focus=False)

    if window == "terminal":
        assert (result.status, result.actual_where) == ("opened", "terminal")
        invocation = ["/bin/sh", opened.read_text()]
    else:
        assert (result.status, result.actual_where) == ("manual", "manual")
        invocation = ["/bin/sh", "-c", result.detail["command"]]
    subprocess.run(invocation, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, check=True)
    assert json.loads(observed.read_bytes()) == ["PATH" if use_path else "bundle", str(account)]
    assert searched_homes == ([] if use_path else [account])
