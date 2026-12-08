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
