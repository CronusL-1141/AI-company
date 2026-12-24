"""Recreate selected install surfaces from an archived release in a disposable home."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[2]
# The last release: the step after a release moves it on (scripts/release_baseline.py --advance).
DEFAULT_TAG = "v" + json.loads(
    (REPOSITORY / "scripts" / "released_generations.json").read_text(encoding="utf-8"))["released_version"]

_INSTALL = """
import os, runpy, sys
from pathlib import Path

source, mode, profile = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
python = Path(sys.argv[5])
assert python.samefile(sys.executable)
# Framework Python can report the framework's command rather than the symlink
# that launched it. Record the disposable interpreter path in the old install.
sys.executable = str(python)
sys.path.insert(0, str(source / "src"))

def isolated(event, args):
    if event == "subprocess.Popen":
        # Model a machine without Git or the Claude CLI visible to the old installers.
        executable, command = args[:2]
        # Windows audits list2cmdline(argv) with no explicit executable.
        if executable is None and isinstance(command, str):
            executable = command.partition(" ")[0]
        if executable in ("git", "claude"):
            raise FileNotFoundError(executable)
        raise AssertionError((event, executable))
    if event in ("socket.connect", "socket.getaddrinfo", "os.system", "os.exec"):
        raise AssertionError(event)

sys.addaudithook(isolated)
import aiteam
assert Path(aiteam.__file__).resolve().is_relative_to(source / "src")

if mode == "cc":
    installer = runpy.run_path(str(source / "install.py"))
    installer["apply_config_dir"](str(profile))
    installer["register_hooks"](source)
    assert not installer["FAILED"], installer["FAILED"]
    installer["register_global_mcp"](source)
    installer["record_install"](source)
elif mode == "plugin":
    os.environ["CLAUDE_CONFIG_DIR"] = str(profile)
    os.environ["CLAUDE_PLUGIN_ROOT"] = str(source / "plugin")
    plugin = runpy.run_path(str(source / "plugin/hooks/auto_install.py"))
    core = plugin["_hook_core"](plugin["_user_notice"]())
    assert plugin["_sync_main_chain"](core) > 0
    plugin["_mark_plugin_chain"](core, aiteam.__version__)
else:
    assert mode == "codex"
    os.environ["CODEX_HOME"] = str(profile)
    adapter = runpy.run_path(str(source / "scripts/codex_adapter.py"))
    assert adapter["install"](source, profile, Path(sys.executable), dry_run=False, api_url=sys.argv[4]) == 0
"""


@dataclass(frozen=True)
class ReleasedInstall:
    source: Path
    python: Path
    version: str

    def populate(self, program, mode: str, root: Path) -> None:
        assert root.is_relative_to(program.home)
        result = subprocess.run(
            [*program.prefix, str(self.python), "-I", "-S", "-B", "-X", "utf8", "-c", _INSTALL,
             str(self.source), mode, str(root), program.url, str(self.python)],
            cwd=program.work, env=program.env, stdin=subprocess.DEVNULL,
            timeout=30, capture_output=True, encoding="utf-8",
        )
        assert result.returncode == 0, (result.stdout, result.stderr)


def archive_release(program, tag: str) -> ReleasedInstall:
    git = shutil.which("git")
    assert git, "Git is required to read the release tag from the checkout"
    env = program.env | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1"}
    command = [git, "-C", str(REPOSITORY)]
    commit = subprocess.check_output(
        [*command, "rev-parse", "--verify", "--end-of-options", f"refs/tags/{tag}^{{commit}}"],
        cwd=program.work, env=env, timeout=10, encoding="utf-8",
    ).strip()
    archive = program.home / "release.tar"
    subprocess.run(
        [*command, "archive", "--format=tar", f"--output={archive}", commit, "install.py", "pyproject.toml",
         "scripts/codex_adapter.py", "scripts/codex_runtime.py", "plugin", "src"],
        cwd=program.work, env=env, check=True, timeout=30,
    )
    source = program.home / "发布源码"
    with tarfile.open(archive) as release:
        release.extractall(source, filter="data")
    archive.unlink()
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert tag == f"v{project['version']}"
    python = Path(sys.executable).resolve()
    if os.name == "posix":
        original = python
        python = program.home / "旧安装 Python" / "python3.12"
        python.parent.mkdir()
        python.symlink_to(original)
    _register_editable(program, source, python, project)
    print(f"Released source {tag} at {commit}")
    return ReleasedInstall(source, python, project["version"])


def _register_editable(program, source: Path, python: Path, project: dict) -> None:
    """Supply local Python registration for the archived source without running pip."""
    # Isolated mode ignores PYTHONUTF8, so select the pipe encoding on the command line.
    user_site = subprocess.check_output(
        [*program.prefix, str(python), "-I", "-S", "-B", "-X", "utf8", "-c",
         "import site; print(site.getusersitepackages())"],
        cwd=program.work, env=program.env,
        timeout=10, encoding="utf-8",
    ).strip()
    site = Path(user_site)
    assert site.resolve().is_relative_to(program.home)
    dist = site / f"{project['name'].replace('-', '_')}-{project['version']}.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n", encoding="utf-8",
    )
    (site / "_editable_impl_ai_team_os.pth").write_text(str(source / "src") + "\n", encoding="utf-8")
    # Unlike the archived installer, the registered command runs with normal site discovery.
    imported = subprocess.check_output(
        [*program.prefix, str(python), "-B", "-X", "utf8", "-c", "import aiteam; print(aiteam.__file__)"],
        cwd=program.work, env=program.env, timeout=10, encoding="utf-8",
    ).strip()
    assert Path(imported).samefile(source / "src/aiteam/__init__.py"), imported
