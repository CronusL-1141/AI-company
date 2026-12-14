"""Exercise the launch construction check through its repository CLI."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER = "scripts/check_session_launch.py"
PACKAGE = "src/aiteam/api/session_launch/"
ROUTE = "src/aiteam/api/routes/session_launch.py"
WINDOWS = PACKAGE + "windows.py"
HOST = PACKAGE + "launch_script.py"
FILES = PACKAGE + "files.py"
SOURCES = PACKAGE + "sources.py"
WINDOW_SOURCE = """
    import asyncio
    import os
    from pathlib import Path
    from aiteam import executables

    _PROBE_TIMEOUT = 3
    _OPEN_TIMEOUT = 12
    _ENV_NAMES = {"HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR"}

    def _window_env():
        env = {key: value for key, value in os.environ.items()
               if key in _ENV_NAMES or key.startswith("LC_")}
        env["PATH"] = os.defpath
        return env

    def _find_orca():
        return executables.find("orca")

    def _find_open():
        path = Path("/usr/bin/open")
        return path if executables.is_executable(path) else None

    async def _run(argv, timeout):
        proc = await asyncio.create_subprocess_exec(*argv, env=_window_env())
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)

    async def orca_window(command, selector, title):
        orca = await asyncio.to_thread(_find_orca)
        await _run([str(orca), "status", "--json"], _PROBE_TIMEOUT)
        await _run([str(orca), "repo", "list", "--json"], _PROBE_TIMEOUT)
        argv = [str(orca), "terminal", "create", "--worktree", selector,
                "--title", title, "--command", command, "--json"]
        argv.append("--focus")
        return await _run(argv, _OPEN_TIMEOUT)

    async def terminal(script, focus):
        opener = _find_open()
        argv = [str(opener), "-a", "Terminal"]
        if not focus:
            argv.append("-g")
        argv.append(str(script))
        return await _run(argv, _OPEN_TIMEOUT)
"""
HOST_SOURCE = """
    def _host_args(row, *, no_daemon, mode):
        args = []
        if row.host == "codex":
            if mode == "server":
                return ["app-server", "--listen"]
            if mode == "server_help":
                return ["app-server", "--help"]
            if mode == "remote":
                args.extend(("--remote", "-C"))
            if no_daemon:
                args.append("--no-daemon")
            if row.model:
                args.extend(["-m", row.model])
        else:
            args.extend(["--session-id", row.session_id])
            if row.model:
                args.extend(["--model", row.model])
        return args
"""
FILES_SOURCE = """
    import os
    from aiteam.paths import os_data_dir
    from .sources import source_line

    def launch_root():
        return os_data_dir() / "launches"

    def first_message(row, language):
        return source_line(source=row.source, language=language) + "\\n" + row.prompt

    def _write(path, content, mode):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)

    def prepare_files(row, language):
        folder = launch_root() / row.id
        folder.mkdir(mode=0o700, parents=True)
        _write(folder / "prompt.txt", first_message(row, language), 0o600)
        return folder

    def write_script(folder, content):
        _write(folder / "terminal.command", content, 0o700)
"""


def _write(root: Path, name: str, source: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(tree)], check=True, capture_output=True)
    _write(tree, PACKAGE + "__init__.py", "async def launch(): pass\n")
    _write(tree, ROUTE, "from aiteam.api import session_launch as launcher\n\n"
           "async def create():\n    return await launcher.launch()\n")
    _write(tree, WINDOWS, dedent(WINDOW_SOURCE).lstrip())
    _write(tree, HOST, dedent(HOST_SOURCE).lstrip())
    _write(tree, FILES, dedent(FILES_SOURCE).lstrip())
    _write(tree, SOURCES, "def source_line(*, source, language):\n    return source\n")
    return tree


def _check(tree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(ROOT / CHECKER), "--root", str(tree)], cwd=tree,
                          capture_output=True,
                          text=True, timeout=30)


def test_untracked_channel_route_cannot_import_launch(tmp_path):
    tree = _tree(tmp_path)
    path = "src/aiteam/api/routes/channels.py"
    _write(tree, path, "from .. import session_launch as launcher\n")

    result = _check(tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{path}:1" in result.stdout
    assert "[3]" in result.stdout


def test_expected_constructions_pass(tmp_path):
    tree = _tree(tmp_path)
    _write(tree, ".worktrees/another/src/aiteam/api/routes/channels.py",
           "from aiteam.api.session_launch import launch\n")

    result = _check(tree)

    assert result.returncode == 0, result.stdout + result.stderr


def test_lifecycle_and_notice_can_use_maintenance_functions(tmp_path):
    tree = _tree(tmp_path)
    _write(tree, "src/aiteam/api/deps.py", "from aiteam.api.session_launch import files, service, settings\n"
           "async def shutdown():\n    settings.start({}, None)\n"
           "    await service.drain()\n    await files.cleanup_expired()\n")
    _write(tree, "src/aiteam/api/launch_arrivals.py", "from .session_launch.files import cleanup_launch\n"
           "async def arrived(launch_id):\n    await cleanup_launch(launch_id)\n")
    _write(tree, "src/aiteam/services/notices/detectors/session_launch_intro.py",
           "from aiteam.api.session_launch import settings as flags\n"
           "def enabled():\n    return flags.agent_enabled()\n")

    result = _check(tree)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(("path", "before", "after", "rule"), [
    (WINDOWS, "env=_window_env()", "env=os.environ.copy()", 1),
    (WINDOWS, "env=_window_env()", "env=_window_env(), shell=True", 1),
    (WINDOWS, "opener = _find_open()", "opener = Path('/usr/bin/env')", 1),
    (WINDOWS, 'key in _ENV_NAMES or key.startswith("LC_")', "True", 1),
    (WINDOWS, 'env["PATH"] = os.defpath', 'env["UNLISTED"] = os.defpath', 1),
    (HOST, 'args.append("--no-daemon")', 'args.append("--resume")', 2),
    (HOST, '["app-server", "--listen"]', '["exec", "--listen"]', 2),
    (HOST, '("--remote", "-C")', '("--remote", "--no-daemon", "-C")', 2),
    (HOST, "args = []", 'args = ["exec"]', 2),
    (ROUTE, "return await launcher.launch()", "await launcher.launch()\n    return await launcher.launch()", 3),
    ("src/aiteam/api/launch_arrivals.py", "", "from .session_launch import launch as run\nrun()\n", 3),
    (WINDOWS, "_OPEN_TIMEOUT = 12", "_OPEN_TIMEOUT = 16", 4),
    (WINDOWS, "import os", "import os\nimport threading", 4),
    (FILES, 'launch_root() / row.id', 'Path.home() / row.id', 5),
    (FILES, 'folder / "prompt.txt"', 'folder / ".claude.json"', 5),
    (FILES, "os.open(path,", 'os.open("/tmp/other",', 5),
    (WINDOWS, '"terminal", "create"', '"terminal", "send"', 6),
    (FILES, 'source_line(source=row.source, language=language) + "\\n" + row.prompt',
     'row.prompt + "\\n" + source_line(source=row.source, language=language)', 7),
    (SOURCES, "source, language", "source, language, prompt", 7),
    (FILES, "source=row.source", "source=row.prompt", 7),
    ("src/aiteam/mcp/new_tool.py", "", 'URL = "/api/settings/session-launch"\n', 8),
], ids=["env", "shell", "alternate-executable", "env-without-filter", "env-extra-key", "resume", "invalid-server",
        "invalid-remote", "host-subcommand", "second-caller", "observer-launches", "timeout", "threading",
        "outside-folder", "trust-file",
        "writer-replaces-target", "orca-send", "body-first",
        "source-accepts-body", "body-passed-to-source", "mcp-switch"])
def test_each_mutation_is_rejected(tmp_path, path, before, after, rule):
    tree = _tree(tmp_path)
    original = (tree / path).read_text(encoding="utf-8") if before else ""
    if before:
        assert original.count(before) == 1
    _write(tree, path, original.replace(before, after, 1))

    result = _check(tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"[{rule}]" in result.stdout, result.stdout


def test_untracked_python_file_must_parse(tmp_path):
    tree = _tree(tmp_path)
    malformed = PACKAGE + "unfinished.py"
    _write(tree, malformed, "async def unfinished(\n")

    result = _check(tree)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{malformed}: 无法解析" in result.stdout
