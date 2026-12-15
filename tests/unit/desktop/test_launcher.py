"""Run the desktop console entries against a temporary installation."""

import json
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""
PYTHON = Path("python/python.exe" if WINDOWS else "python/bin/python3.12")
BUILD = "v1.2.3-mac_arm64"
BUILD_IDS = json.loads(Path(__file__).with_name("launcher-build-ids.json").read_text(encoding="utf-8"))
INPUT = b"stdin \x00\xff\n"
STDERR = "标准错误\n".encode()
ARGS = ("含 空格", '引号"内嵌', "末尾 空格\\", "", "--", "-I")
CONTEXT_KEYS = (
    "AITEAM_DATA_DIR",
    "AITEAM_DB_PATH",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "CLAUDE_SESSION_ID",
    "CODEX_THREAD_ID",
)

# Use a native executable on both platforms. It forwards interpreter options to
# the test's CPython, and records the requested module as a fixture argument.
PYTHON_STAND_IN = r"""
use std::{env, process::Command};

fn main() {
    let mut args = env::args_os().skip(1).peekable();
    let mut python = Command::new(env!("LAUNCHER_TEST_PYTHON"));
    while args.peek().is_some_and(|arg| arg != "-m") {
        python.arg(args.next().unwrap());
    }
    python.arg(env!("LAUNCHER_TEST_PROBE"))
        .args(args)
        .env("LAUNCHER_TEST_EXECUTABLE", env::current_exe().unwrap());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        panic!("cannot run fixture Python: {}", python.exec());
    }
    #[cfg(windows)]
    std::process::exit(python.status().unwrap().code().unwrap_or(1));
}
"""


def compile_rust(rustc: str, source: Path, output: Path, *, env=None):
    subprocess.run(
        [rustc, "--edition=2021", "-D", "warnings", str(source), "-o", str(output)],
        check=True,
        env=env,
        timeout=60,
    )


@pytest.fixture(scope="module")
def binaries(tmp_path_factory):
    rustc = os.environ.get("RUSTC")
    if rustc is None:
        rustc = shutil.which("rustc")
        if rustc is None or subprocess.run(
            [rustc, "--version"], capture_output=True, timeout=20,
        ).returncode != 0:
            pytest.skip("native launcher tests require rustc; set RUSTC to the real compiler")
    stage = tmp_path_factory.mktemp("launcher-binaries")
    launcher = stage / ("aiteam" + EXE)
    compile_rust(rustc, ROOT / "desktop" / "launcher" / "main.rs", launcher)
    source = stage / "python.rs"
    source.write_text(PYTHON_STAND_IN, encoding="utf-8")
    interpreter = stage / ("python" + EXE)
    compile_rust(
        rustc,
        source,
        interpreter,
        env={
            **os.environ,
            "LAUNCHER_TEST_PYTHON": sys.executable,
            "LAUNCHER_TEST_PROBE": str(Path(__file__).with_name("test_launcher_fixture.py")),
        },
    )
    return launcher, interpreter


@dataclass
class Installation:
    root: Path
    project: Path
    env: dict[str, str]
    interpreter: Path

    def install_build(self, build: str) -> Path:
        version = self.root / "versions" / build
        python = version / PYTHON
        python.parent.mkdir(parents=True)
        shutil.copy2(self.interpreter, python)
        return version

    def run(self, name="aiteam", args=ARGS):
        return subprocess.run(
            [str(self.root / (name + EXE)), *args],
            cwd=self.project,
            env=self.env,
            input=INPUT,
            capture_output=True,
            timeout=20,
        )


@pytest.fixture
def installation(tmp_path, binaries):
    launcher, interpreter = binaries
    root = tmp_path / "初始 安装"
    root.mkdir()
    for name in ("aiteam", "aiteam-app", "aiteam-host"):
        shutil.copy2(launcher, root / (name + EXE))
    project = tmp_path / "调用 项目"
    project.mkdir()
    home = tmp_path / "用户 目录"
    home.mkdir()
    temp = tmp_path / "临时 目录"
    temp.mkdir()
    external = tmp_path / "外部 命令"
    external.mkdir()
    # A fallback would have a runnable interpreter, which is externally visible.
    for name in (["python.exe"] if WINDOWS else ["python", "python3", "python3.12"]):
        shutil.copy2(interpreter, external / name)

    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "TMPDIR": str(temp),
        "TMP": str(temp),
        "TEMP": str(temp),
        "PATH": str(external),
        "AITEAM_DATA_DIR": str(home / "数据"),
        "AITEAM_DB_PATH": str(home / "数据" / "业务.db"),
        "CLAUDE_CONFIG_DIR": str(home / "宿主甲"),
        "CODEX_HOME": str(home / "宿主乙"),
        "CLAUDE_SESSION_ID": "fixture-claude-session",
        "CODEX_THREAD_ID": "fixture-codex-thread",
        "AITEAM_DESKTOP_ROOT": str(project),
        "AITEAM_DESKTOP_VERSION_DIR": str(project),
        "AITEAM_BUILD_ID": "inherited",
    }
    if WINDOWS:
        env["SystemRoot"] = os.environ["SystemRoot"]
    install = Installation(root, project, env, interpreter)
    install.install_build(BUILD)
    (root / "CURRENT").write_bytes(BUILD.encode() + b"\n")
    return install


def observation(result):
    assert result.returncode == 23, result.stderr.decode("utf-8", errors="replace")
    assert result.stderr.replace(b"\r\n", b"\n") == STDERR
    return json.loads(result.stdout)


def assert_launcher_error(result, *details):
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 1, stderr
    assert result.stdout == b""
    assert stderr.startswith("desktop launcher: ")
    for detail in details:
        assert detail in stderr


def symlink(link: Path, target: Path):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as error:
        if WINDOWS and error.winerror == 1314:
            pytest.skip("creating symlinks requires Windows Developer Mode or privilege")
        raise


@pytest.mark.parametrize(
    ("name", "module"),
    [("aiteam", "aiteam"), ("aiteam-app", "aiteam"), ("aiteam-host", "aiteam.desktop.host")],
)
def test_entries_preserve_invocation_context_and_standard_streams(installation, name, module):
    # Given a moved installation and a project with spaces and non-ASCII characters
    # When a caller invokes each console entry
    # Then the selected interpreter receives the original context and arguments
    install = installation
    install.root = install.root.rename(install.root.with_name("移动 后的安装"))
    version = install.root / "versions" / BUILD

    result = observation(install.run(name))

    assert result["argv"] == ["-m", module, *ARGS]
    assert result["stdin"] == INPUT.hex()
    assert Path(result["cwd"]).resolve() == install.project.resolve()
    assert Path(result["interpreter"]).resolve() == (version / PYTHON).resolve()
    assert Path(result["root"]).resolve() == install.root.resolve()
    assert Path(result["version"]).resolve() == version.resolve()
    assert result["build"] == BUILD
    assert result["context"] == {name: install.env[name] for name in CONTEXT_KEYS}


@pytest.mark.parametrize("build", BUILD_IDS["invalid"], ids=lambda item: repr(item[:24]))
def test_invalid_current_never_launches_another_build(installation, build):
    # Given an invalid CURRENT and a usable PREVIOUS
    # When a caller invokes the console entry
    # Then the launcher reports the pointer error without starting Python
    root = installation.root
    (root / "PREVIOUS").write_bytes(BUILD.encode() + b"\n")
    (root / "CURRENT").write_bytes(build.encode() + b"\n")

    assert_launcher_error(installation.run(), "invalid CURRENT", "valid build ID")


@pytest.mark.parametrize(
    "contents", [b"\xff", BUILD.encode() + b"\n\n", BUILD.encode() + b"\r"],
    ids=["invalid-utf8", "extra-line", "bare-cr"],
)
def test_current_must_be_one_utf8_line(installation, contents):
    (installation.root / "CURRENT").write_bytes(contents)
    assert_launcher_error(installation.run(), "CURRENT")


@pytest.mark.parametrize("missing", ["pointer", "versions", "build", "python"])
def test_missing_selected_resources_never_use_another_interpreter(installation, missing):
    # Given a missing part of the selected runtime and a Python on PATH
    # When a caller invokes the console entry
    # Then only the selected runtime's error is reported
    root = installation.root
    version = root / "versions" / BUILD
    (root / "PREVIOUS").write_bytes(b"older\n")
    installation.install_build("older")

    if missing == "pointer":
        (root / "CURRENT").unlink()
        detail = "CURRENT"
    elif missing == "versions":
        (root / "versions").rename(root / "inactive-versions")
        detail = "versions directory"
    elif missing == "build":
        (root / "CURRENT").write_bytes(b"unavailable\n")
        detail = "unavailable"
    else:
        (version / PYTHON).unlink()
        detail = "bundled Python"

    assert_launcher_error(installation.run(), detail)


@pytest.mark.parametrize("resource", ["pointer", "version", "python"])
def test_layout_resources_require_the_expected_file_type(installation, resource):
    root = installation.root
    version = root / "versions" / BUILD
    if resource == "pointer":
        pointer = root / "CURRENT"
        pointer.unlink()
        pointer.mkdir()
        details = ("CURRENT", "regular file")
    elif resource == "version":
        version.rename(version.with_name("replaced"))
        version.touch()
        details = ("selected version", "must be a directory")
    else:
        python = version / PYTHON
        python.unlink()
        python.mkdir()
        details = ("bundled Python", "regular file")

    assert_launcher_error(installation.run(), *details)


@pytest.mark.parametrize("redirect", ["pointer", "versions", "version", "python-root", "python"])
def test_installation_links_cannot_redirect_the_interpreter(installation, tmp_path, redirect):
    # Given a link that redirects the pointer or runtime outside its layout
    # When a caller invokes the console entry
    # Then the launcher reports the offending component before it runs Python
    root = installation.root
    versions = root / "versions"
    version = versions / BUILD
    path, label = {
        "pointer": (root / "CURRENT", "CURRENT"),
        "versions": (versions, "versions directory"),
        "version": (version, "selected version"),
        "python-root": (version / "python", "bundled Python"),
        "python": (version / PYTHON, "bundled Python"),
    }[redirect]
    outside = path.rename(tmp_path / "越界 资源")
    symlink(path, outside)

    assert_launcher_error(installation.run(), label, "redirects")


def test_version_link_cannot_redirect_to_previous_build(installation):
    old = installation.install_build("older")
    current = installation.root / "versions" / BUILD
    current.rename(current.with_name("replaced"))
    symlink(current, old)

    assert_launcher_error(installation.run(), "selected version", "redirects")


def test_bundled_interpreter_can_link_within_its_runtime(installation):
    python = installation.root / "versions" / BUILD / PYTHON
    target = python.rename(python.with_name("actual-python" + EXE))
    symlink(python, target)

    result = observation(installation.run())

    assert Path(result["interpreter"]).resolve() == target.resolve()


def test_corrupt_python_does_not_run_through_a_shell(installation):
    python = installation.root / "versions" / BUILD / PYTHON
    python.write_bytes(b"echo unexpected shell fallback\nexit 23\n")

    assert_launcher_error(installation.run(), "cannot run bundled Python")


@pytest.mark.skipif(WINDOWS, reason="POSIX signal exit status")
def test_console_entry_preserves_signal_termination(installation):
    result = installation.run(args=("terminate",))
    assert result.returncode == -signal.SIGTERM
    assert result.stdout == result.stderr == b""


@pytest.mark.parametrize("build", [item for item in BUILD_IDS["valid"] if len(item) < 128])
def test_valid_build_ids_select_the_named_directory(installation, build):
    root = installation.root
    version = root / "versions" / build
    if not version.is_dir():
        installation.install_build(build)
    (root / "CURRENT").write_bytes(build.encode())

    result = observation(installation.run())

    assert result["build"] == build
    assert Path(result["version"]).resolve() == version.resolve()


def test_current_accepts_maximum_length_build_id(installation):
    build = max(BUILD_IDS["valid"], key=len)
    assert len(build) == 128
    (installation.root / "CURRENT").write_bytes(build.encode() + b"\r\n")

    # The parser reaches directory lookup without relying on Windows long path policy.
    assert_launcher_error(installation.run(), "selected version directory", build)


def test_pointer_replacement_selects_new_build_on_next_launch(installation):
    # Given two builds and an explicit update to CURRENT
    # When a caller invokes the same console entry again
    # Then the new process has the new interpreter and build identity
    root = installation.root
    following = installation.install_build("replacement-2")
    first = observation(installation.run())
    (root / "PREVIOUS").write_bytes(BUILD.encode() + b"\n")
    pointer = root / "CURRENT.next"
    pointer.write_bytes(b"replacement-2\r\n")
    pointer.replace(root / "CURRENT")

    second = observation(installation.run())

    assert first["build"] == BUILD
    assert second["build"] == "replacement-2"
    assert Path(second["interpreter"]).resolve() == (following / PYTHON).resolve()


def test_python_children_ignore_project_and_user_imports(installation, tmp_path):
    # Given Python overrides and shadow modules in the project and user site
    # When the selected interpreter starts a child through sys.executable
    # Then neither process imports from those locations
    env = installation.env
    user_site = Path(subprocess.check_output(
        [sys.executable, "-I", "-X", "utf8", "-c", "import site; print(site.getusersitepackages())"],
        env=env,
        encoding="utf-8",
        timeout=20,
    ).strip())
    assert user_site.is_relative_to(tmp_path)
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text("print('unexpected user site')\n", encoding="utf-8")
    external = Path(env["PATH"])
    for path in (installation.project, external):
        (path / "fractions.py").write_text("raise RuntimeError('shadow module')\n", encoding="utf-8")
    env.update(
        PYTHONHOME=str(external),
        PYTHONPATH=str(external),
        PYTHONIOENCODING="ascii",
        PYTHONUSERBASE=str(external),
        PYTHONSAFEPATH="",
        PYTHONNOUSERSITE="",
        _PYTHON_SYSCONFIGDATA_NAME="outside",
        VIRTUAL_ENV=str(external),
        __PYVENV_LAUNCHER__=str(external / ("python" + EXE)),
    )

    result = observation(installation.run(args=("observe-child",)))

    assert result["isolated"] == 1
    assert result["python_overrides"] == []
    parent = result["python"]
    assert result["child"] == parent
    assert Path(parent["cwd"]).resolve() == installation.project.resolve()
    assert not parent["user_site_enabled"]
    assert parent["safe_path"]
    assert parent["dont_write_bytecode"]
    assert parent["utf8_mode"] == 1
    assert parent["python_environment"] == {
        "PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
    }
