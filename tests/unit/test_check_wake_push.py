"""I26 (scripts/check_wake_push.py) catches the writes it promises to catch.

Each case copies the checker and the real files it has registrations for into a
scratch git repository, injects one change and runs the checker there, so the real
tree is never edited.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# The checker, the scrub module, the API module and every file with a registered string.
FILES = (
    "scripts/check_wake_push.py",
    "scripts/check_session_terminal.py",
    "src/aiteam/session_env.py",
    "src/aiteam/api/app.py",
    "src/aiteam/mcp/_autostart.py",
    "src/aiteam/runtime/center.py",
    "src/aiteam/runtime/identity.py",
    "src/aiteam/runtime/foreground.py",
    "src/aiteam/runtime/provider.py",
    "src/aiteam/runtime/process.py",
    "src/aiteam/runtime/restart.py",
    "src/aiteam/runtime/restart_worker.py",
    "scripts/install_center_launchd.py",
    "scripts/codex_runtime.py",
    "src/aiteam/services/external_exec_guard.py",
    "src/aiteam/cli/commands/up_cmd.py",
    "plugin/hooks/session_bootstrap.py",
    "src/aiteam/hooks/session_bootstrap.py",
    "install.py",
    # Item 7: the channel identity code
    "src/aiteam/storage/channel_identities.py",
    "src/aiteam/api/channel_identity.py",
    "src/aiteam/api/channel_recipients.py",
    "src/aiteam/services/notices/_identity_note_text.py",
    "src/aiteam/api/channel_identity_reads.py",
    "src/aiteam/api/codex_vscode.py",
    "src/aiteam/api/channel_identity_observer.py",
    "src/aiteam/api/session_presence.py",
    "src/aiteam/types.py",
    "src/aiteam/api/routes/channel_identities.py",
    "src/aiteam/services/notices/identity_note.py",
    # Items 1, 5, 6, 7 and 8: the push code and the entry's one caller
    *sorted(str(path.relative_to(ROOT)) for path in (ROOT / "src/aiteam/api/wake_push").glob("*.py")),
    "src/aiteam/storage/wake_push.py",
    "src/aiteam/api/routes/channels.py",
    "src/aiteam/api/session_registry.py",
)


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    for name in FILES:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, tree / name)
    subprocess.run(["git", "init", "-q", str(tree)], check=True, capture_output=True)
    return tree


def _check(tree: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "scripts/check_wake_push.py"], cwd=tree,
                          capture_output=True, text=True, timeout=60)


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_copied_tree_passes(tmp_path):
    result = _check(_tree(tmp_path))
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("name", [
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
    "CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS", "CLAUDE_CODE_CHILD_NOTES_DIR",
])
def test_missing_required_name_fails(tmp_path, name):
    tree = _tree(tmp_path)
    scrub = tree / "src/aiteam/session_env.py"
    source = scrub.read_text(encoding="utf-8")
    entry = f'    "{name}",\n'
    assert source.count(entry) == 1
    scrub.write_text(source.replace(entry, ""), encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 1
    assert "缺必剔变量" in result.stdout, result.stdout
    assert name in result.stdout, result.stdout


def test_second_unlaunched_command_in_a_registered_scope_fails(tmp_path):
    """A registration covers one string: a second one beside it may not borrow it."""
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/runtime/identity.py",
            '\n_LEAK_CMD = ["python", "-m", "uvicorn", "aiteam.api.app:create_app"]\n')

    result = _check(tree)

    assert result.returncode == 1
    assert "命中 2 处" in result.stdout, result.stdout


def test_launch_without_scrubbed_env_fails(tmp_path):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/mcp/_autostart.py",
            '\n\ndef _relaunch():\n'
            '    subprocess.Popen(["python", "-m", "uvicorn", "aiteam.api.app:create_app"])\n')

    result = _check(tree)

    assert result.returncode == 1
    assert "没有带 env=scrub_session_env" in result.stdout, result.stdout


def test_guard_identity_registration_does_not_exempt_api_launch(tmp_path):
    tree = _tree(tmp_path)
    guard = tree / "src/aiteam/runtime/identity.py"
    source = guard.read_text(encoding="utf-8")
    anchor = 'API_APP = "aiteam.api.app:create_app"\n'
    assert source.count(anchor) == 1
    guard.write_text(source.replace(anchor, anchor +
                     'subprocess.Popen(["python", "-m", "uvicorn", API_APP])\n'), encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 1
    assert "没有带 env=scrub_session_env" in result.stdout, result.stdout


@pytest.mark.parametrize("module", ["serve", "restart_worker"])
def test_new_module_launch_without_clean_environment_fails(tmp_path, module):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/mcp/_autostart.py",
            f'\nsubprocess.Popen(["python", "-m", "aiteam.runtime.{module}"])\n')
    result = _check(tree)
    assert result.returncode == 1
    assert "没有带 env=scrub_session_env" in result.stdout, result.stdout


def test_checked_restart_command_cannot_hide_its_environment_behind_an_action_map(tmp_path):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/mcp/_autostart.py", """
def start_selected(action):
    selected = {"restart": "aiteam.runtime.restart_worker", "status": "inspect"}[action]
    subprocess.Popen(["python", "-m", selected], env=os.environ)
""")
    result = _check(tree)
    assert result.returncode == 1
    assert "_autostart.py" in result.stdout and "没有带 env=scrub_session_env" in result.stdout


@pytest.mark.parametrize(("file", "safe", "leak"), [
    ("process", "env = scrub_session_env()", "env = dict(os.environ)"),
    ("process", "env=environment,", "env=os.environ,"),
    ("process", "os.execve(args[0], args, clean)", "os.execve(args[0], args, env)"),
    ("foreground", "    scrub_process_env()", "    pass"),
    ("restart_worker", "env=env,", "env=os.environ,"),
])
def test_runtime_launch_paths_always_scrub_before_handoff(tmp_path, file, safe, leak):
    tree = _tree(tmp_path)
    target = tree / f"src/aiteam/runtime/{file}.py"
    source = target.read_text(encoding="utf-8")
    assert source.count(safe) == 1
    target.write_text(source.replace(safe, leak), encoding="utf-8")
    result = _check(tree)
    assert result.returncode == 1
    assert f"runtime/{file}.py" in result.stdout, result.stdout
    assert "scrub_" in result.stdout, result.stdout


@pytest.mark.parametrize("line", [
    "import psutil\n",
    "from aiteam.clock import utc_now\n",
    "from . import clock\n",
], ids=["third-party", "aiteam", "relative"])
def test_scrub_module_imports_the_standard_library_only(tmp_path, line):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/session_env.py", line)

    result = _check(tree)

    assert result.returncode == 1
    assert "剔除模块只许导入标准库" in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "line"), [
    ("src/aiteam/api/channel_identity.py",
     "\nasync def _leak(repo):\n    await repo.set_channel_cursor('x', 'global', 'p', None)\n"),
    ("src/aiteam/storage/channel_identities.py",
     "\nfrom aiteam.storage.models import ChannelReadCursorModel  # noqa: F401\n"),
    ("src/aiteam/api/channel_identity_observer.py", "\n_SQL = 'UPDATE channel_read_cursors SET last_read_at = 0'\n"),
    ("src/aiteam/api/routes/channel_identities.py", "\n_ACK = '/api/channels/global/read-cursor'\n"),
    ("src/aiteam/services/notices/identity_note.py",
     "\nasync def _leak(repo):\n    await repo.set_channel_cursor('x', 'global', 'p', None)\n"),
], ids=["writer-method", "cursor-model", "cursor-table", "ack-route", "note-writer"])
def test_identity_code_that_names_the_watermark_writer_fails(tmp_path, path, line):
    """Item 7: the identity code says who holds a name, never how far a name has read."""
    tree = _tree(tmp_path)
    _append(tree / path, line)

    result = _check(tree)

    assert result.returncode == 1
    assert path in result.stdout and "不写已读水位" in result.stdout, result.stdout


def test_a_missing_identity_file_fails(tmp_path):
    """Renaming a file of the identity code must not take it out of item 7 quietly."""
    tree = _tree(tmp_path)
    (tree / "src/aiteam/api/session_presence.py").unlink()

    result = _check(tree)

    assert result.returncode == 1
    assert "src/aiteam/api/session_presence.py: 缺失" in result.stdout, result.stdout


ENTRY = "src/aiteam/api/wake_push/entry.py"
SWITCHES = "src/aiteam/api/wake_push/switches.py"
POLICY = "src/aiteam/api/wake_push/policy.py"
TYPES = "src/aiteam/types.py"
OBSERVER = "src/aiteam/api/wake_push/observer.py"
TEMPLATE = "src/aiteam/api/wake_push/template.py"
CC = "src/aiteam/api/wake_push/claude_code.py"
CODEX = "src/aiteam/api/wake_push/codex.py"
ORCA = "src/aiteam/api/wake_push/orca.py"
LIVE_GUARD = "\n    if not live():\n        return\n"


def _replace(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(("path", "line", "expected"), [
    ("src/aiteam/api/routes/channels.py", "\n\ndef again(repo, msg, request):\n"
     "    wake_on_message(repo, msg, WakeOrigin.of_channel_request(request))\n", "PUSH_ENTRY_CALLERS"),
    ("src/aiteam/api/routes/channels.py", "\n\nfrom aiteam.api.wake_push.registry import TRANSPORTS\n",
     "传输只许在推送模块"),
    (POLICY, "\n\ndef spin():\n    while True:\n        pass\n", "while 循环"),
    (POLICY, "\n\nimport threading\n", "用了 threading"),
    (POLICY, "\n\nasync def nap():\n    await asyncio.sleep(1)\n", "asyncio.sleep"),
    ("src/aiteam/storage/wake_push.py", "\n\nfrom aiteam.storage.models import ChannelReadCursorModel\n",
     "推送代码不写已读水位"),
    ("src/aiteam/mcp/tools/wake.py", "from aiteam.api.wake_push import switches\n", "工具面不得碰推送代码"),
    ("src/aiteam/mcp/tools/wake.py", "PATH = '/api/settings/wake-push'\n", "推送开关不进工具面"),
], ids=["second-caller", "transports-outside", "while", "threading", "sleep", "watermark", "mcp-import",
        "mcp-route"])
def test_push_code_violations_fail(tmp_path, path, line, expected):
    tree = _tree(tmp_path)
    (tree / path).parent.mkdir(parents=True, exist_ok=True)
    if not (tree / path).exists():
        (tree / path).write_text("", encoding="utf-8")
    _append(tree / path, line)
    result = _check(tree)
    assert result.returncode == 1
    assert expected in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "old", "new", "expected"), [
    (POLICY, "FANOUT_CAP = 4", "FANOUT_CAP = 5", "FANOUT_CAP = 5，应在 (0, 4] 之内"),
    (POLICY, "FANOUT_CAP = 4", "FANOUT_CAP = 2 + 2", "FANOUT_CAP 不是数字字面量"),
    (SWITCHES, "CC_ENABLED_DEFAULT = True", "CC_ENABLED_DEFAULT = bool(1)", "CC_ENABLED_DEFAULT 不是模块级布尔字面量"),
    (ENTRY, LIVE_GUARD, "\n    if not message.mentions:\n        return\n", "第一条语句应是开关与可用性判断"),
    (OBSERVER, "\n    if not live():\n        return None\n", "\n", "observe_turn 的第一条语句应是开关判断"),
    (ENTRY, "    if not live_for(item.target.harness):\n", "    if not item.target.harness:\n",
     "传输调用之前没有再查一次开关"),
], ids=["fanout-over", "not-literal", "default-not-literal", "entry-check-first", "observer-check-first",
        "recheck-before-transport"])
def test_push_code_rules_are_held(tmp_path, path, old, new, expected):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)
    result = _check(tree)
    assert result.returncode == 1
    assert expected in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "line"), [
    ("src/aiteam/api/wake_push/entry.py", "\n\nimport socket\nFAMILY = socket.AF_UNIX\n"),
    ("src/aiteam/api/wake_push/template.py",
     "\n\nasync def _side(path):\n    return await asyncio.open_unix_connection(path)\n"),
], ids=["entry-af-unix", "template-open-unix-connection"])
def test_a_unix_socket_outside_the_claude_code_transport_fails(tmp_path, path, line):
    tree = _tree(tmp_path)
    _append(tree / path, line)
    result = _check(tree)
    assert result.returncode == 1
    assert "unix socket 只许出现在 src/aiteam/api/wake_push/claude_code.py" in result.stdout, result.stdout


@pytest.mark.parametrize("line", [
    "connection.sendall(b'unwanted')", "connection.write(b'unwanted')",
    "socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)", "asyncio.open_unix_connection('/tmp/other')",
])
def test_editor_window_probe_cannot_become_a_second_transport(tmp_path, line):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/api/codex_vscode.py", f"\ndef another(connection):\n    {line}\n")
    result = _check(tree)
    assert result.returncode != 0
    assert "VS Code" in result.stdout


@pytest.mark.parametrize(("old", "new"), [
    ("if not _is_owned_peer(peer, expected_peer_pid):", "if False:"),
    ("await _require_owner(self._verify, self._deadline)", "pass"),
    ("sock=peer,", "path=str(path),"),
    ("peer.setblocking(False)", "socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)"),
])
def test_codex_protocol_has_one_verified_endpoint_and_rechecks_before_send(tmp_path, old, new):
    tree = _tree(tmp_path)
    _replace(tree / "src/aiteam/api/wake_push/codex_rpc.py", old, new)
    result = _check(tree)
    assert result.returncode == 1 and "Codex 共享后端" in result.stdout, result.stdout


ACCEPT = "scripts/wake_push_accept.py"
ACCEPT_USE = ("from aiteam.api.wake_push.claude_code import TRANSPORT\n\n\n"
              "async def send(target, push):\n    return await TRANSPORT.deliver(target, push)\n")


def test_the_acceptance_script_may_call_a_transport(tmp_path):
    tree = _tree(tmp_path)
    (tree / ACCEPT).write_text(ACCEPT_USE, encoding="utf-8")
    result = _check(tree)
    assert result.returncode == 0, result.stdout


def test_another_script_may_not_call_a_transport(tmp_path):
    tree = _tree(tmp_path)
    (tree / "scripts/wake_push_other.py").write_text(ACCEPT_USE, encoding="utf-8")
    result = _check(tree)
    assert result.returncode == 1
    assert "scripts/wake_push_other.py:1: 用了传输 TRANSPORT" in result.stdout, result.stdout
    assert ".deliver()" in result.stdout, result.stdout


def test_a_listed_user_that_no_longer_uses_a_transport_fails(tmp_path):
    tree = _tree(tmp_path)
    (tree / ACCEPT).write_text("print('dry run')\n", encoding="utf-8")
    result = _check(tree)
    assert result.returncode == 1
    assert f"{ACCEPT}: 登记在 TRANSPORT_USERS 但已不用传输" in result.stdout, result.stdout


CC_LIMIT, CODEX_LIMIT = "WRITE_BUDGET_S = 2.0\n", "QUEUE_TIMEOUT_SECONDS = 15\n"


@pytest.mark.parametrize(("path", "old", "new", "expected"), [
    (CC, CC_LIMIT, CC_LIMIT, None),
    (CC, CC_LIMIT, "WRITE_BUDGET_S = 5\n", "WRITE_BUDGET_S = 5，应在 (0, 3] 之内"),
    (CODEX, CODEX_LIMIT, "QUEUE_TIMEOUT_SECONDS = 21\n", "QUEUE_TIMEOUT_SECONDS = 21，应在 (0, 20] 之内"),
    (CC, CC_LIMIT, CC_LIMIT + "WRITE_BUDGET_S = 1.0\n", "WRITE_BUDGET_S 定义了 2 次，应恰好 1 次"),
    (CODEX, CODEX_LIMIT, "", "QUEUE_TIMEOUT_SECONDS 定义了 0 次，应恰好 1 次"),
], ids=["cc-within", "cc-over", "codex-over", "cc-twice", "codex-missing"])
def test_transport_time_limits_are_defined_once_within_their_caps(tmp_path, path, old, new, expected):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)
    result = _check(tree)
    if expected is None:
        assert result.returncode == 0, result.stdout
    else:
        assert result.returncode == 1
        assert expected in result.stdout, result.stdout


# Items 3 and 4. Each case is one way a push could carry something other than the renderer output.
FRAME = '{"type": "user", "message": {"content": text}}'
WRITE = "                writer.write(line)\n"
SEND = "failure = await _write(reach.socket_path, frame_bytes(text))"
WRITE_FAILED = "        if failure is not None:\n"
QUEUE = "result = await queue(binary, home, target.session_id, text,"
CODEX_END = "TRANSPORT = CodexTransport()\n"
PUSH_CASES = [
    # item 3: the template's inputs and its one call
    (TEMPLATE, "def render(channel: str, unread: int, from_host: WakeSender, number: str, language: str)",
     "def render(channel: str, unread: int, from_host: WakeSender, number: str, language: str, extra: str = '')",
     "形参须恰为"),
    (TEMPLATE, "async def text_for(target: Target, push: Push) -> str:\n",
     "def _again(push):\n    return render(push.channel, 1, push.from_host, '', 'en')\n\n\n"
     "async def text_for(target: Target, push: Push) -> str:\n", "LAN 行登记"),
    (TEMPLATE, "async def text_for(target: Target, push: Push) -> str:\n",
     "def render(*args):\n    return 'raw'\n\n\n"
     "async def text_for(target: Target, push: Push) -> str:\n", "render() 须恰有一个模块级定义"),
    # item 3, transport half: what reaches the socket
    (CC, SEND,
     "failure = await _write(reach.socket_path, frame_bytes(push.channel))", "只由 text_for() 赋值"),
    (CC, SEND,
     "text = push.channel\n        " + SEND, "只由 text_for() 赋值"),
    (CC, SEND,
     "failure = await _write(reach.socket_path, b'raw')", "frame_bytes(text) 的直接调用"),
    (CC, WRITE, WRITE + "                writer.write(b'x')\n", "往 socket 写的只许是"),
    (CC, WRITE, "                writer.write(line + b'')\n", "往 socket 写的只许是"),
    (CC, WRITE, "                line = b'raw'\n" + WRITE, "line 形参不得重新赋值"),
    (CC, WRITE_FAILED,
     "        print(frame_bytes(text))\n" + WRITE_FAILED, "只许直接作 _write() 的实参"),
    (CC, WRITE_FAILED,
     "        logger.info('%s', push.sender)\n" + WRITE_FAILED, "出现 sender"),
    (CC, "    if record is None:\n", "    logger.info('%s', record.name)\n    if record is None:\n", "出现 name"),
    (TEMPLATE, "    label = _HOST_LABELS[from_host][language]\n",
     "    label = _HOST_LABELS[from_host][language]\n    content = ''\n", "出现 content"),
    # item 3, Codex half: what reaches the command line
    (CODEX, QUEUE, QUEUE.replace("text,", "push.channel,"), "只由 text_for() 赋值"),
    (CODEX, QUEUE, "text = push.channel\n        " + QUEUE, "只由 text_for() 赋值"),
    (CODEX, '"--message", text]', '"--message", text.strip()]', "须是拉起子进程那个函数的形参"),
    (CODEX, "    argv = [", "    text = text.strip()\n    argv = [", "须是拉起子进程那个函数的形参"),
    (CODEX, CODEX_END, CODEX_END + "_QUEUE = queue\n", "只许被直接调用"),
    (CODEX, CODEX_END, CODEX_END + "\n\ndef _peek(message):\n    return message.content\n", "出现 content"),
    # item 4: the frame's shape
    (CC, FRAME, '{"type": "user", "from": "x", "message": {"content": text}}', "帧须恰为"),
    (CC, FRAME, '{"type": "user", "message": {"content": text, "priority": "high"}}', "帧须恰为"),
    (CC, FRAME, '{"type": "user", "message": {"content": text}, **{}}', "帧须恰为"),
    (CC, FRAME, '{"type": "user", "message": {"content": "raw"}}', "须直接使用 frame_bytes() 的原始形参"),
    (CC, FRAME, 'dict(type="user", message={"content": text})', "不得用 dict() 构造"),
    (CC, CC_LIMIT, CC_LIMIT + "_AUTH = 'auth'\n", "不带 auth"),
    (CC, CC_LIMIT, CC_LIMIT + "_LINE = '{\"from-mode\": \"plan\"}'\n", "不带 auth"),
    (CC, CC_LIMIT, CC_LIMIT + "_KEY = 'x.key'\n", ".key"),
]
PUSH_IDS = [
    "render-sixth-param", "second-render-call", "redefined-pointer", "frame-of-raw-channel", "text-rebound",
    "write-raw-bytes", "second-socket-write", "write-built-bytes", "line-rebound", "frame-outside-write",
    "others-sender", "others-name",
    "others-content", "codex-raw-channel", "codex-text-rebound", "codex-argv-built", "codex-param-rebound",
    "codex-launcher-handed-on", "codex-others-content", "frame-from-key", "frame-priority-key", "frame-unpacked",
    "frame-raw-content", "frame-dict-call",
    "auth-literal", "quoted-from-mode", "key-file-literal",
]


@pytest.mark.parametrize(("path", "old", "new", "message"), PUSH_CASES, ids=PUSH_IDS)
def test_a_push_carrying_more_than_the_template_fails(tmp_path, path, old, new, message):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)

    result = _check(tree)

    assert result.returncode == 1
    assert message in result.stdout, result.stdout


@pytest.mark.parametrize(
    "path", [TEMPLATE, CC, CODEX, ORCA], ids=["template", "cc-transport", "codex-transport", "orca"],
)
def test_a_missing_template_or_transport_fails(tmp_path, path):
    tree = _tree(tmp_path)
    (tree / path).unlink()

    result = _check(tree)

    assert result.returncode == 1
    assert f"{path}: 缺失" in result.stdout, result.stdout


# ------------------------------------------------------------ item 9: the Codex command

CODEX_ARGV = 'argv = [str(binary), "queue", "--thread", thread_id, "--message", text]\n'


@pytest.mark.parametrize(("old", "new", "message"), [
    (CODEX_ARGV, CODEX_ARGV.replace("text]", 'text, "--resume"]'), "--resume"),
    (CODEX_ARGV, CODEX_ARGV.replace("text]", "text, *extra]"), "恰为 6 项"),
    (CODEX_ARGV, CODEX_ARGV.replace('"--thread", thread_id, "--message"', '"--message", thread_id, "--thread"'),
     "第 2 项须为 '--thread'"),
    (CODEX_ARGV, CODEX_ARGV.replace("thread_id,", '"leader-codex",'), "第 3 项不得是字面量"),
    (CODEX_ARGV, CODEX_ARGV.replace("str(binary)", '"sh"'), "第 0 项不得是字面量"),
    ("create_subprocess_exec(\n", "create_subprocess_shell(\n", "恰有一处 create_subprocess_exec"),
    ("stdin=asyncio.subprocess.DEVNULL", "stdin=asyncio.subprocess.PIPE", "stdin 须接空"),
    ("stdin=asyncio.subprocess.DEVNULL,", "stdin=asyncio.subprocess.DEVNULL, shell=False,", "shell= 参数"),
    ("asyncio.timeout(QUEUE_TIMEOUT_SECONDS)", "asyncio.timeout(60)", "asyncio.timeout(QUEUE_TIMEOUT_SECONDS)"),
], ids=["resume-flag", "extra-items", "swapped-flags", "thread-literal", "shell-program", "shell-launch",
        "stdin-pipe", "shell-keyword", "timeout-unused"])
def test_a_codex_command_off_its_fixed_shape_fails(tmp_path, old, new, message):
    tree = _tree(tmp_path)
    path = tree / CODEX
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    path.write_text(source.replace(old, new), encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 1
    assert CODEX in result.stdout and message in result.stdout, result.stdout


ORCA_SEND = '        reply = await _run([binary, "terminal", "send", "--terminal", pane.handle, "--text", text,\n'
ORCA_CALL = "return await orca.submit("
ORCA_POINTER_CALL = "template.orca_pointer(push.codex_wake_id)"
ORCA_VERIFY = "verify=partial(_still_bound, target, writer, view, pending),"
ORCA_WAITER = "asyncio.timeout(ORCA_TIMEOUT_SECONDS)"
ORCA_CHILD_WAIT = "            stdout, _ = await child.communicate()"
ORCA_POINTER_VALIDATION = ('    if not isinstance(wake_id, str) or not _WAKE_ID.fullmatch(wake_id):\n'
                           '        raise TemplateInvalidError("codex_wake_id")\n'
                           "    return (f'[AI Team OS channel]")


@pytest.mark.parametrize(("path", "old", "new", "message"), [
    pytest.param(ORCA, '"terminal", "show",', '"terminal", "interrupt",', "固定的本机命令", id="interrupt"),
    pytest.param(ORCA, '"--screen", "--limit", "6",', '"--limit", "6",', "固定的本机命令", id="read-not-screen"),
    pytest.param(ORCA, '"--enter", "--wait-submit", "2", "--environment", "local",',
                 '"--enter", "--wait-submit", "2", "--environment", "remote",', "固定的本机命令", id="remote-send"),
    pytest.param(ORCA, '"--enter", "--wait-submit",', '"--wait-submit",', "固定的本机命令", id="no-enter"),
    pytest.param(ORCA, '"--enter", "--wait-submit",', '"--enter", "--enter", "--wait-submit",',
                 "固定的本机命令", id="extra-enter"),
    pytest.param(ORCA, '"--enter", "--wait-submit",', '"--clear", "--enter", "--wait-submit",',
                 "固定的本机命令", id="clear-input"),
    pytest.param(ORCA, ORCA_SEND, ORCA_SEND.replace('"--text", text', '"--text", screen["tail"]'),
                 "固定的本机命令", id="screen-text"),
    pytest.param(ORCA, "    return _outcome(",
                 '    await _run([binary, "terminal", "send", "--terminal", pane.handle, "--text", text,\n'
                 '                "--enter", "--wait-submit", "2", "--environment", "local", "--json"])\n'
                 "    return _outcome(", "各恰好一次", id="two-sends"),
    pytest.param(ORCA, ORCA_SEND, "        for _ in range(2):\n    " + ORCA_SEND,
                 "不得在循环中", id="send-loop"),
    pytest.param(ORCA, '        reply = await _run([binary, "terminal", "send",',
                 '        def retry():\n            return _run\n'
                 '        reply = await retry()([binary, "terminal", "send",',
                 "只许由 submit() 直接等待", id="runner-alias"),
    pytest.param(ORCA, "create_subprocess_exec(", "create_subprocess_shell(", "create_subprocess_exec", id="shell"),
    pytest.param(ORCA, "*argv, env=env,", "*argv, env=env, shell=True,", "shell= 参数", id="shell-keyword"),
    pytest.param(ORCA, "binary = await asyncio.to_thread(_find)", 'binary = Path("/bin/sh")',
                 "须使用 Orca 可执行文件", id="shell-binary"),
    pytest.param(ORCA, "    if not await verify():", '    text += "extra"\n    if not await verify():',
                 "text 形参不得重新赋值", id="rebound-text"),
    pytest.param(ORCA, "ORCA_TIMEOUT_SECONDS = 6", "ORCA_TIMEOUT_SECONDS = 600",
                 "ORCA_TIMEOUT_SECONDS = 600", id="cap"),
    pytest.param(ORCA, ORCA_WAITER, "asyncio.timeout(600)", ORCA_WAITER, id="timeout-unused"),
    pytest.param(ORCA, ORCA_CHILD_WAIT, "            pass\n" + ORCA_CHILD_WAIT[4:],
                 "子进程等待须由 asyncio.timeout(ORCA_TIMEOUT_SECONDS) 限定", id="timeout-outside"),
    pytest.param(CODEX, ORCA_POINTER_CALL, '"other"', "只许使用 template.orca_pointer", id="bypass-renderer"),
    pytest.param(CODEX, ORCA_POINTER_CALL, "text", "只许使用 template.orca_pointer", id="full-text"),
    pytest.param(CODEX, ORCA_POINTER_CALL, "template.orca_pointer(target.receipt_id)",
                 "只许使用 template.orca_pointer", id="different-receipt"),
    pytest.param(CODEX, "and push.codex_wake_id and target.receipt_id == push.codex_wake_id",
                 "and target.receipt_id == push.codex_wake_id", "缺少必要条件：push.codex_wake_id", id="no-wake-id"),
    pytest.param(CODEX, " and target.receipt_id == push.codex_wake_id", "",
                 "缺少必要条件：target.receipt_id == push.codex_wake_id", id="no-receipt-match"),
    pytest.param(CODEX, '        if (view and view.launch_source == "orca" and view.mode == "standalone"\n',
                 '        if (view and view.launch_source == "orca"\n',
                 '缺少必要条件：view.mode == "standalone"', id="no-standalone"),
    pytest.param(CODEX, " and writer.window_unambiguous", "",
                 "缺少必要条件：writer.window_unambiguous", id="no-writer-check"),
    pytest.param(CODEX, ORCA_VERIFY, "verify=None,",
                 "verify 须复核同一窗口绑定", id="no-binding-check"),
    pytest.param(CODEX, "transport.offer_orca(existing, root, pending)", "transport.offer_orca(existing, root)",
                 "只许首投和已排队的合并提醒", id="drop-queued-recheck"),
    pytest.param(CODEX, "fallback = await self.offer_orca(target, push)",
                 "await self.offer_orca(target, push)\n        fallback = await self.offer_orca(target, push)",
                 "只许首投和已排队的合并提醒", id="duplicate-direct-call"),
    pytest.param(CODEX, "view.shared_socket, target.session_id, text, push.codex_wake_id,",
                 f"view.shared_socket, target.session_id, {ORCA_POINTER_CALL}, push.codex_wake_id,",
                 "共享窗口须使用 template.text_for", id="short-pointer-in-shared-window"),
    pytest.param(CODEX, ORCA_CALL, "for _ in range(2): " + ORCA_CALL,
                 "不得在循环中", id="caller-loop"),
    pytest.param(ORCA, "    if not await verify():", "    if False:",
                 "发送前须复核窗口绑定", id="no-final-verify"),
    pytest.param(TEMPLATE, "def orca_pointer(wake_id: str)", "def orca_pointer(wake_id: str, channel: str)",
                 "orca_pointer() 的形参须恰为 wake_id", id="orca-pointer-extra-input"),
    pytest.param(TEMPLATE, ORCA_POINTER_VALIDATION, "    return (f'[AI Team OS channel]",
                 "须先验证原生唤醒 ID", id="orca-pointer-unvalidated"),
    pytest.param(TEMPLATE, 'project_id).\\n[AI Team OS wake {wake_id}]', 'project_id).\\n[AI Team OS wake {content}]',
                 "固定的 214 字节短指针", id="orca-pointer-body"),
    pytest.param(TEMPLATE, 'project_id).\\n[AI Team OS wake {wake_id}]',
                 'project_id). Extra\\n[AI Team OS wake {wake_id}]', "固定的 214 字节短指针", id="orca-pointer-length"),
    pytest.param(TEMPLATE, "return _codex_pointer(channel, codex_wake_id, mention, project_id, language)",
                 "return content", "须直接返回 Codex 指针", id="return-body"),
    pytest.param(TEMPLATE, '    return f"{hint}\\n[AI Team OS wake {wake_id}]"',
                 '    return f"{hint}\\n{content}\\n[AI Team OS wake {wake_id}]"', "不碰正文", id="pointer-body"),
    pytest.param("src/aiteam/api/wake_push/specs.py", "push.codex_wake_id, target.project_id",
                 "None, target.project_id", "push.codex_wake_id", id="drop-wake-id-in-spec"),
])
def test_orca_wake_is_one_local_pointer_send(tmp_path, path, old, new, message):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)

    result = _check(tree)

    assert result.returncode == 1, result.stdout
    assert path in result.stdout and message in result.stdout, result.stdout


def test_orca_adapter_cannot_be_imported_by_another_caller(tmp_path):
    tree = _tree(tmp_path)
    _append(tree / POLICY, "\nfrom .orca import submit as submit_to_orca\n")

    result = _check(tree)

    assert result.returncode == 1, result.stdout
    assert POLICY in result.stdout and "Orca 传输只许由" in result.stdout, result.stdout


SWITCHES = "src/aiteam/api/wake_push/switches.py"
QUEUE_LIMIT = "QUEUE_TIMEOUT_SECONDS = 15\n"
QUEUE_TIMEOUT = "        async with asyncio.timeout(QUEUE_TIMEOUT_SECONDS):\n"


@pytest.mark.parametrize("move", ["moved-out", "imported", "shadowed"])
def test_the_codex_timeout_must_be_its_own_bounded_literal(tmp_path, move):
    """Item 9: the limit asyncio.timeout() takes is the Codex file's own, whatever item 6 counts elsewhere."""
    tree = _tree(tmp_path)
    if move == "moved-out":  # defined once in the package still, but codex.py no longer has it
        _replace(tree / CODEX, QUEUE_LIMIT, "")
        _append(tree / SWITCHES, "\n" + QUEUE_LIMIT)
    elif move == "imported":  # defined in another file and imported from there
        _replace(tree / CODEX, QUEUE_LIMIT, "")
        _append(tree / SWITCHES, "\n" + QUEUE_LIMIT)
        imported = "from aiteam.api.wake_push.switches import QUEUE_TIMEOUT_SECONDS\n"
        _replace(tree / CODEX, "import asyncio\n", "import asyncio\n" + imported)
    else:  # the module-level literal stays; the call reads a local one past the cap
        _replace(tree / CODEX, QUEUE_TIMEOUT, "        QUEUE_TIMEOUT_SECONDS = 600\n" + QUEUE_TIMEOUT)

    result = _check(tree)

    assert result.returncode == 1
    assert f"{CODEX}" in result.stdout and "本文件模块级" in result.stdout, result.stdout


@pytest.mark.parametrize("line", ['_FLAG = "--remote"\n', '_RESUME = f"--resume={1}"\n'], ids=["remote", "f-string"])
def test_a_resume_or_remote_literal_anywhere_in_the_codex_file_fails(tmp_path, line):
    tree = _tree(tmp_path)
    _append(tree / CODEX, line)

    result = _check(tree)

    assert result.returncode == 1
    assert "不替用户恢复线程" in result.stdout, result.stdout


SPECS = "src/aiteam/api/wake_push/specs.py"


def test_source_specs_are_required(tmp_path):
    tree = _tree(tmp_path)
    (tree / SPECS).unlink(missing_ok=True)

    result = _check(tree)

    assert result.returncode == 1
    assert SPECS in result.stdout and "SOURCE_SPECS" in result.stdout, result.stdout


@pytest.mark.parametrize("branch", [
    "if push.source == WakeSource.CHANNEL:\n        pass",
    "if push.source.value in {'channel', 'lan'}:\n        pass",
    "match push.source:\n        case 'channel':\n            pass",
    "origin = push.source\n    if origin == 'channel':\n        pass",
], ids=["enum", "string-membership", "match", "aliased-source"])
def test_branching_on_source_outside_spec_lookup_fails(tmp_path, branch):
    tree = _tree(tmp_path)
    _append(tree / POLICY, "\n\ndef _route(push):\n    " + branch + "\n")

    result = _check(tree)

    assert result.returncode == 1
    assert POLICY in result.stdout and "按来源分支" in result.stdout, result.stdout


@pytest.mark.parametrize("writer", ["set_channel_cursor", "ack_inbox"])
def test_watermark_write_at_an_unregistered_site_fails(tmp_path, writer):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/api/routes/channels.py",
            f"\n\nasync def _second_writer(repo):\n    await repo.{writer}('x', 'global', 'p', None)\n")

    result = _check(tree)

    assert result.returncode == 1
    assert "_second_writer" in result.stdout and writer in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "name", "oversize"), [
    (TEMPLATE, "BODY_MAX_CHARS", 16001),
    (TYPES, "CODEX_SILENCE_SECONDS", 1801),
], ids=["body-length", "no-activity"])
@pytest.mark.parametrize("mutation", ["missing", "oversize", "duplicate"])
def test_body_and_silence_limits_are_required_and_bounded(tmp_path, path, name, oversize, mutation):
    tree = _tree(tmp_path)
    target = tree / path
    old, = (line for line in target.read_text(encoding="utf-8").splitlines(keepends=True)
            if line.startswith(f"{name} = "))
    new, expected = {
        "missing": ("", f"{name} 定义了 0 次"),
        "oversize": (f"{name} = {oversize}\n", f"{name} = {oversize}"),
        "duplicate": (old + old, f"{name} 定义了 2 次"),
    }[mutation]
    _replace(target, old, new)

    result = _check(tree)

    assert result.returncode == 1
    assert expected in result.stdout, result.stdout


def test_presence_cannot_override_the_shared_silence_limit(tmp_path):
    tree = _tree(tmp_path)
    _append(tree / "src/aiteam/api/session_presence.py", "\nCODEX_SILENCE_SECONDS = 599\n")
    result = _check(tree)
    assert result.returncode == 1
    assert "CODEX_SILENCE_SECONDS 定义了 2 次" in result.stdout


@pytest.mark.parametrize("source", [
    "TAKEOVER_WINDOW_HOURS = 1",
    "async def choose(store): return await store.latest_sender()",
    "async def observe_again(store): await store.record_sent()",
], ids=["old-limit", "pick-a-sender", "record-takeover"])
def test_the_push_entry_cannot_restore_sender_based_addressing(tmp_path, source):
    tree = _tree(tmp_path)
    _append(tree / ENTRY, f"\n{source}\n")
    result = _check(tree)
    assert result.returncode == 1 and "最近发件人" in result.stdout, result.stdout


@pytest.mark.parametrize(("old", "new", "message"), [
    ("SOURCE_SPECS = {", "SOURCE_SPECS = dict({", "模块级字典字面量"),
    ("WakeSource.LAN:", "WakeSource.CHANNEL:", "CHANNEL、LAN 各一行"),
    ("return SOURCE_SPECS[source]", "return SOURCE_SPECS.get(source)", "按唯一入参取规格"),
], ids=["computed-table", "duplicate-source", "fallback"])
def test_source_specs_have_a_fixed_table_and_lookup(tmp_path, old, new, message):
    tree = _tree(tmp_path)
    path = tree / SPECS
    if new.endswith("dict({"):
        _replace(path, "\n}\n", "\n})\n")
    _replace(path, old, new)

    result = _check(tree)

    assert result.returncode == 1
    assert SPECS in result.stdout and message in result.stdout, result.stdout


@pytest.mark.parametrize("mutation", ["missing-call", "side-call", "missing-write"])
def test_delivery_cursor_advances_only_from_turn_observation(tmp_path, mutation):
    tree = _tree(tmp_path)
    observer = tree / OBSERVER
    if mutation == "missing-call":
        _replace(observer, "await _advance_delivered_cursor(repo, project_id, channel, reader)", "pass")
        expected = "observe_turn: 命中 0 处水位推进调用"
    elif mutation == "side-call":
        _append(observer, "\n\nasync def _other(repo):\n"
                          "    await _advance_delivered_cursor(repo, 'p', 'global', 'x')\n")
        expected = "只许由 observe_turn() 直接调用"
    else:
        _replace(observer, ".set_channel_cursor(", ".other_write(")
        expected = "_advance_delivered_cursor: 命中 0 处水位推进调用"

    result = _check(tree)

    assert result.returncode == 1
    assert expected in result.stdout, result.stdout


@pytest.mark.parametrize(("path", "old", "new", "expected"), [
    (SPECS, "renderer=render_local,", "", "CHANNEL 行登记"),
    (SPECS, "renderer=render,", "renderer=render_local,", "LAN 行登记"),
    (SPECS, "SOURCE_SPECS = {", "render_local = lambda *args: 'raw'\nSOURCE_SPECS = {", "CHANNEL 行登记"),
    (TEMPLATE, "def render_local(", "def _missing_local_renderer(", "render_local() 须恰有一个模块级定义"),
    (TEMPLATE, "def render_local(", "def render_local(extra, ", "形参须恰为"),
    (TEMPLATE, ", codex_wake_id: str | None = None", "", "形参须恰为"),
    (TEMPLATE, ', project_id: str = ""', "", "形参须恰为"),
    (TEMPLATE, 'reply_to: str = "") -> str:', ') -> str:', "形参须恰为"),
    (TEMPLATE, "return spec.renderer(*spec.render_args(target, push, language))",
     "return push.content", "只许返回由来源规格选定的渲染函数"),
    (TEMPLATE, "spec_for(push.source)", "spec_for(WakeSource.CHANNEL)", "只许返回由来源规格选定的渲染函数"),
], ids=["missing-renderer", "wrong-row", "rebound-renderer", "missing-local", "extra-parameter", "no-receipt-id",
        "no-project-id", "no-reply-name", "raw-return", "fixed-source"])
def test_local_renderer_uses_the_registered_source_path(tmp_path, path, old, new, expected):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)

    result = _check(tree)

    assert result.returncode == 1
    assert expected in result.stdout, result.stdout


def test_the_local_renderer_cannot_be_imported_under_an_alias_for_another_caller(tmp_path):
    tree = _tree(tmp_path)
    _append(tree / POLICY, "\n\nfrom .template import render_local as _render_direct\n\n\n"
            "def _rerender(*args):\n    return _render_direct(*args)\n")

    result = _check(tree)

    assert result.returncode == 1
    assert POLICY in result.stdout and "只许在" in result.stdout, result.stdout
