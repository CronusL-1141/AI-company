"""Opt-in desktop runtime probe with a verified native CPython archive."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PROBE = ROOT / "desktop" / "probes" / "runtime"
MANIFEST = json.loads((PROBE / "cpython.json").read_text(encoding="utf-8"))
PLATFORMS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Windows", "amd64"): "x86_64-pc-windows-msvc",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}
WINDOWS = sys.platform == "win32"
LAUNCHER = "runtime-probe.exe" if WINDOWS else "runtime-probe"
PROJECT_ARGUMENTS = ("参数 含空格", 'quote"inside', "trailing\\", "")
INPUT = "stdin 输入\n"


def bundle_python(version_dir: Path) -> Path:
    return version_dir.joinpath("python", "python.exe" if WINDOWS else "bin/python3.12")


@pytest.fixture(scope="module")
def app_install(tmp_path_factory):
    assets = os.environ.get("AITEAM_TEST_B0_ASSETS")
    if assets is None:
        pytest.skip("Set AITEAM_TEST_B0_ASSETS to the directory with the pinned CPython archive")
    target = PLATFORMS.get((platform.system(), platform.machine().lower()))
    if target is None:
        pytest.fail("No pinned desktop runtime archive for this machine")
    version, release = MANIFEST["version"], MANIFEST["release"]
    archive = Path(assets) / f"cpython-{version}+{release}-{target}-install_only_stripped.tar.gz"
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    assert digest == MANIFEST["sha256"][target], f"CPython archive SHA-256 mismatch: {archive.name}"
    root = tmp_path_factory.mktemp("desktop-runtime") / "初始 安装"
    install = root / "versions" / "sample"
    install.mkdir(parents=True)
    (root / "CURRENT").write_bytes(b"sample\n")
    rustc = os.environ.get("RUSTC", "rustc")
    subprocess.run(
        [rustc, "--edition=2021", "-Dwarnings", str(PROBE / "launcher.rs"), "-o", str(root / LAUNCHER)],
        check=True,
        timeout=60,
    )
    with tarfile.open(archive, "r:gz") as payload:
        payload.extractall(install, filter="data")
    python = bundle_python(install)
    purelib = subprocess.check_output(
        [str(python), "-I", "-B", "-X", "utf8", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
        encoding="utf-8",
        timeout=20,
    ).strip()
    site = Path(purelib).resolve()
    assert site.is_relative_to(install.resolve())
    package = ROOT / "src" / "aiteam"
    shutil.copytree(package, site / "aiteam", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(PROBE / "entry_fixture.py", site / "b0_runtime_fixture.py")

    source_hooks = package / "hooks"
    hooks = install / "hooks"
    active_hooks = hooks / "versions" / "sample"
    active_hooks.mkdir(parents=True)
    (hooks / "CURRENT").write_bytes(b"sample\n")
    shutil.copy2(source_hooks / "entry_stub.py", hooks / "entry.py")
    shutil.copy2(source_hooks / "hook_core.py", active_hooks / "hook_core.py")
    shutil.copy2(PROBE / "hook_fixture.py", active_hooks / "entry.py")
    return root


@pytest.fixture(scope="module")
def moved_install(app_install, tmp_path_factory):
    destination = tmp_path_factory.mktemp("moved")
    # Rename a complete copy so the original CLI check works in any pytest order.
    before = shutil.copytree(app_install, destination / "移动 之前", symlinks=True)
    return before.rename(destination / "移动 之后")


def runtime_environment(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "用户 目录"
    home.mkdir()
    data = home / "测试 数据"
    data.mkdir()
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "AITEAM_DATA_DIR": str(data),
        "PATH": os.defpath,
    }
    if WINDOWS:
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def run_entry(root: Path, entry: str, cwd: Path, env: dict[str, str]) -> dict:
    completed = subprocess.run(
        [str(root / LAUNCHER), entry, *PROJECT_ARGUMENTS],
        cwd=cwd,
        input=INPUT.encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=20,
    )
    stderr = completed.stderr.decode("utf-8")
    assert completed.returncode == 23, stderr
    assert stderr.splitlines() == ["stderr 输出"]
    observation = json.loads(completed.stdout)
    assert Path(observation["cwd"]) == cwd.resolve()
    assert observation["argv"] == list(PROJECT_ARGUMENTS)
    assert observation["stdin"] == INPUT
    assert observation["entry"] == entry
    assert Path(observation["data_dir"]) == Path(env["AITEAM_DATA_DIR"]).resolve()
    return observation


def test_cli_inherits_cwd_standard_streams_and_exit_status(app_install, tmp_path):
    cwd = tmp_path / "项目 目录"
    cwd.mkdir()
    run_entry(app_install, "cli", cwd, runtime_environment(tmp_path))


@pytest.mark.parametrize("entry", ["api", "mcp", "hook", "cli"])
def test_moved_entries_and_children_use_the_bundled_runtime(moved_install, tmp_path, entry):
    cwd = tmp_path / "项目 目录"
    cwd.mkdir()
    project_python = cwd / "项目 Python"
    project_python.mkdir()
    shadow = "raise RuntimeError('imported a project module')\n"
    (cwd / "aiteam.py").write_text(shadow, encoding="utf-8")
    (project_python / "aiteam.py").write_text(shadow, encoding="utf-8")
    for name in (["python.exe"] if WINDOWS else ["python", "python3", "python3.12"]):
        shutil.copy2(moved_install / LAUNCHER, project_python / name)
    env = {
        **runtime_environment(tmp_path),
        "PATH": str(project_python),
        "VIRTUAL_ENV": str(project_python),
        "PYTHONHOME": str(project_python),
        "PYTHONPATH": str(project_python),
        "__PYVENV_LAUNCHER__": str(project_python / ("python.exe" if WINDOWS else "python3")),
    }

    observation = run_entry(moved_install, entry, cwd, env)

    version = moved_install / "versions" / "sample"
    prefix = (version / "python").resolve()
    python = bundle_python(version).resolve()
    assert Path(observation["python"]) == python
    assert Path(observation["prefix"]) == Path(observation["base_prefix"]) == prefix
    assert observation["version"] == MANIFEST["version"]
    module = Path(observation["aiteam"])
    assert module.is_relative_to(prefix)
    assert module.parts[-3:] == ("site-packages", "aiteam", "__init__.py")
    assert observation["openssl"].startswith("OpenSSL ")
    assert observation["child"] == {
        "python": str(python),
        "aiteam": str(module),
        "cwd": str(cwd.resolve()),
        "user_site_enabled": False,
    }
    if entry == "hook":
        hook_version = (version / "hooks" / "versions" / "sample").resolve()
        assert Path(observation["hook_script"]) == hook_version / "entry.py"
        assert Path(observation["hook_support"]["file"]) == hook_version / "hook_core.py"
        assert observation["hook_support"]["data_dir"] == observation["data_dir"]


def test_missing_bundled_python_reports_the_failure(app_install, tmp_path):
    (tmp_path / "CURRENT").write_bytes(b"missing\n")
    launcher = shutil.copy2(app_install / LAUNCHER, tmp_path / LAUNCHER)
    completed = subprocess.run(
        [launcher, "cli"],
        cwd=tmp_path,
        env=runtime_environment(tmp_path),
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "could not run bundled Python" in completed.stderr
    assert "missing" in completed.stderr
