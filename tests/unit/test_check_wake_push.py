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
    "src/aiteam/session_env.py",
    "src/aiteam/api/app.py",
    "src/aiteam/mcp/_autostart.py",
    "src/aiteam/services/external_exec_guard.py",
    "src/aiteam/cli/commands/up_cmd.py",
    "plugin/hooks/session_bootstrap.py",
    "src/aiteam/hooks/session_bootstrap.py",
    "install.py",
    # Item 7: the channel identity code
    "src/aiteam/storage/channel_identities.py",
    "src/aiteam/api/channel_identity.py",
    "src/aiteam/api/channel_identity_reads.py",
    "src/aiteam/api/channel_identity_observer.py",
    "src/aiteam/api/session_presence.py",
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
    _append(tree / "src/aiteam/mcp/_autostart.py",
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
    guard = tree / "src/aiteam/services/external_exec_guard.py"
    source = guard.read_text(encoding="utf-8")
    anchor = '    app = "aiteam.api.app:create_app"\n'
    assert source.count(anchor) == 1
    guard.write_text(source.replace(anchor, anchor +
                     '    subprocess.Popen(["python", "-m", "uvicorn", app])\n'), encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 1
    assert "没有带 env=scrub_session_env" in result.stdout, result.stdout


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
OBSERVER = "src/aiteam/api/wake_push/observer.py"
TEMPLATE = "src/aiteam/api/wake_push/template.py"
CC = "src/aiteam/api/wake_push/claude_code.py"
CODEX = "src/aiteam/api/wake_push/codex.py"
TURN_DOC = ('    """A session started a turn (its prompt-time notice fetch): waits end, '
            'written pushes get their turn."""\n')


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
    (POLICY, "BUDGET_ATTEMPTS = 6", "BUDGET_ATTEMPTS = 11", "BUDGET_ATTEMPTS = 11"),
    (POLICY, "FANOUT_CAP = 4", "FANOUT_CAP = 2 + 2", "FANOUT_CAP 不是数字字面量"),
    (SWITCHES, "CC_ENABLED_DEFAULT = True", "CC_ENABLED_DEFAULT = bool(1)", "CC_ENABLED_DEFAULT 不是模块级布尔字面量"),
    (ENTRY, '    """Push the mentions of a stored message to the sessions they name, in the background."""\n'
            "    if not live():\n        return\n",
     '    """Push the mentions of a stored message to the sessions they name, in the background."""\n'
     "    if not message.mentions:\n        return\n", "第一条语句应是开关与可用性判断"),
    (OBSERVER, TURN_DOC + "    if not live():\n        return\n", TURN_DOC,
     "observe_turn 的第一条语句应是开关判断"),
    (ENTRY, '    """Read the switch and the source\'s check again, then call the transport once."""\n'
            "    if not live_for(item.target.harness):\n",
     '    """Read the switch and the source\'s check again, then call the transport once."""\n'
     "    if not item.target.harness:\n", "传输调用之前没有再查一次开关"),
], ids=["budget-cap", "not-literal", "default-not-literal", "entry-check-first", "observer-check-first",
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


# Items 3, 4 and 10 (batch S4). Each case is one way a push could carry something
# other than the template, or the display number could start to decide something.
FRAME = '{"type": "user", "message": {"content": text}}'
WRITE = "                writer.write(line)\n"
SEND = "failure = await _write(reach.socket_path, frame_bytes(text))"
DONE = "        return TransportResult(WakeStage.WRITTEN)\n"
QUEUE = "return await queue(self._binary, self._home, target.session_id, text)"
CODEX_END = "TRANSPORT = CodexTransport()\n"
PUSH_CASES = [
    # item 3: the template's inputs and its one call
    (TEMPLATE, "def render(channel: str, unread: int, from_host: WakeSender, number: str, language: str)",
     "def render(channel: str, unread: int, from_host: WakeSender, number: str, language: str, extra: str = '')",
     "形参须恰为"),
    (TEMPLATE, "async def text_for(target: Target, push: Push) -> str:\n",
     "def _again(push):\n    return render(push.channel, 1, push.from_host, '', 'en')\n\n\n"
     "async def text_for(target: Target, push: Push) -> str:\n", "只许出现一处"),
    # item 3, transport half: what reaches the socket
    (CC, SEND,
     "failure = await _write(reach.socket_path, frame_bytes(push.channel))", "只由 text_for() 赋值"),
    (CC, SEND,
     "text = push.channel\n        " + SEND, "只由 text_for() 赋值"),
    (CC, SEND,
     "failure = await _write(reach.socket_path, b'raw')", "frame_bytes(text) 的直接调用"),
    (CC, WRITE, WRITE + "                writer.write(b'x')\n", "往 socket 写的只许是"),
    (CC, WRITE, "                writer.write(line + b'')\n", "往 socket 写的只许是"),
    (CC, DONE,
     "        print(frame_bytes(text))\n" + DONE, "只许直接作 _write() 的实参"),
    (CC, DONE,
     "        logger.info('%s', push.sender)\n" + DONE, "出现 sender"),
    (CC, "    if record is None:\n", "    logger.info('%s', record.name)\n    if record is None:\n", "出现 name"),
    (TEMPLATE, "    label = _HOST_LABELS[from_host][language]\n",
     "    label = _HOST_LABELS[from_host][language]\n    content = ''\n", "出现 content"),
    # item 3, Codex half: what reaches the command line
    (CODEX, QUEUE, QUEUE.replace("text)", "push.channel)"), "只由 text_for() 赋值"),
    (CODEX, QUEUE, "text = push.channel\n        " + QUEUE, "只由 text_for() 赋值"),
    (CODEX, '"--message", text]', '"--message", text.strip()]', "须是拉起子进程那个函数的形参"),
    (CODEX, "    argv = [", "    text = text.strip()\n    argv = [", "须是拉起子进程那个函数的形参"),
    (CODEX, CODEX_END, CODEX_END + "_QUEUE = queue\n", "只许被直接调用"),
    (CODEX, CODEX_END, CODEX_END + "\n\ndef _peek(message):\n    return message.content\n", "出现 content"),
    # item 4: the frame's shape
    (CC, FRAME, '{"type": "user", "from": "x", "message": {"content": text}}', "帧须恰为"),
    (CC, FRAME, '{"type": "user", "message": {"content": text, "priority": "high"}}', "帧须恰为"),
    (CC, FRAME, '{"type": "user", "message": {"content": text}, **{}}', "帧须恰为"),
    (CC, FRAME, 'dict(type="user", message={"content": text})', "不得用 dict() 构造"),
    (CC, CC_LIMIT, CC_LIMIT + "_AUTH = 'auth'\n", "不带 auth"),
    (CC, CC_LIMIT, CC_LIMIT + "_LINE = '{\"from-mode\": \"plan\"}'\n", "不带 auth"),
    (CC, CC_LIMIT, CC_LIMIT + "_KEY = 'x.key'\n", ".key"),
    # item 10: the display number is for display
    (TEMPLATE, "    if number and (from_host", "    if number == 'a1b2':\n        pass\n    if number and (from_host",
     "只许判有无"),
    (TEMPLATE, "    label = _HOST_LABELS[from_host][language]\n",
     "    label = _HOST_LABELS[from_host][language]\n    _SEEN = {number: 1}\n", "只许判有无"),
    (CC, DONE,
     "        if template.display_number(push.from_session) == 'a1b2':\n            pass\n" + DONE,
     "恰被调用一次"),
    (CC, DONE,
     "        if push.from_session:\n            pass\n" + DONE,
     "from_session 只许作"),
]
PUSH_IDS = [
    "render-sixth-param", "second-render-call", "frame-of-raw-channel", "text-rebound", "write-raw-bytes",
    "second-socket-write", "write-built-bytes", "frame-outside-write", "others-sender", "others-name",
    "others-content", "codex-raw-channel", "codex-text-rebound", "codex-argv-built", "codex-param-rebound",
    "codex-launcher-handed-on", "codex-others-content", "frame-from-key", "frame-priority-key", "frame-unpacked",
    "frame-dict-call",
    "auth-literal", "quoted-from-mode", "key-file-literal", "number-compared", "number-as-key",
    "number-call-compared", "from-session-tested",
]


@pytest.mark.parametrize(("path", "old", "new", "message"), PUSH_CASES, ids=PUSH_IDS)
def test_a_push_carrying_more_than_the_template_fails(tmp_path, path, old, new, message):
    tree = _tree(tmp_path)
    _replace(tree / path, old, new)

    result = _check(tree)

    assert result.returncode == 1
    assert message in result.stdout, result.stdout


@pytest.mark.parametrize("path", [TEMPLATE, CC, CODEX], ids=["template", "cc-transport", "codex-transport"])
def test_a_missing_template_or_transport_fails(tmp_path, path):
    tree = _tree(tmp_path)
    (tree / path).unlink()

    result = _check(tree)

    assert result.returncode == 1
    assert f"{path}: 缺失" in result.stdout, result.stdout


# Item 10 lets the sending session's id through as it is: the push entry hands it to the
# Push under the same field name. Only display_number() may read it.
HANDOVER_FILE = "src/aiteam/api/wake_push/handover.py"
HANDOVER = """from aiteam.api.wake_push.transport import Push


class _Decision:
    def push(self, message, count):
        return Push(channel=message.channel, unread=count, from_host=self.origin.sender,
                    from_session=self.origin.from_session, source=self.origin.source)
"""
PASSED_ON = "from_session=self.origin.from_session,"
HANDOVER_CASES = [
    (PASSED_ON, "from_session=self.origin.from_session[:4],"),
    (PASSED_ON, "from_session=self.origin.from_session or 'x',"),
    (PASSED_ON, "from_session=str(self.origin.from_session),"),
    (PASSED_ON, "from_session=self.origin.from_session, number=self.origin.from_session,"),
    ("        return Push(", "        if self.origin.from_session:\n            return None\n        return Push("),
    ("        return Push(", "        seen = self.origin.from_session\n        return Push("),
]
HANDOVER_IDS = ["sliced", "defaulted", "converted", "renamed", "tested", "rebound"]


def test_handing_the_session_id_over_as_it_is_passes(tmp_path):
    tree = _tree(tmp_path)
    (tree / HANDOVER_FILE).write_text(HANDOVER, encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(("old", "new"), HANDOVER_CASES, ids=HANDOVER_IDS)
def test_using_the_session_id_on_the_way_fails(tmp_path, old, new):
    tree = _tree(tmp_path)
    (tree / HANDOVER_FILE).write_text(HANDOVER.replace(old, new), encoding="utf-8")

    result = _check(tree)

    assert result.returncode == 1
    assert "from_session 只许" in result.stdout, result.stdout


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
    ("stderr=asyncio.subprocess.PIPE,\n", "stderr=asyncio.subprocess.PIPE, shell=False,\n", "shell= 参数"),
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
