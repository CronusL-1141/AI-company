"""Build command failures leave the requested version directory unpublished."""

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WHEEL_LOCK = ROOT / "desktop" / "bundle" / "wheels.lock.json"
CPYTHON_LOCK = ROOT / "desktop" / "probes" / "runtime" / "cpython.json"
NATIVE_TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Windows", "amd64"): "x86_64-pc-windows-msvc",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}


@pytest.fixture
def isolated_env(tmp_path):
    home = tmp_path / "用户 目录"
    home.mkdir()
    windows_environment = ("SYSTEMROOT", "WINDIR", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432")
    return {
        "PATH": os.defpath,
        **{key: os.environ[key] for key in windows_environment if key in os.environ},
        **{key: str(home) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMPDIR", "TEMP", "TMP")},
        "AITEAM_DATA_DIR": str(home / "data"),
        "AITEAM_DB_PATH": str(home / "data" / "test.db"),
        "CLAUDE_CONFIG_DIR": str(home / "claude"),
        "CODEX_HOME": str(home / "codex"),
    }


@pytest.fixture
def build_paths(tmp_path):
    return {
        "cpython_archive": tmp_path / "cpython.tar.gz",
        "application_wheel": tmp_path / "ai_team_os-1.0-py3-none-any.whl",
        "wheel_dir": tmp_path / "wheels",
        "version_dir": tmp_path / "版本 暂存",
    }


def build(target, paths, env):
    options = [argument for key, value in paths.items() for argument in ("--" + key.replace("_", "-"), str(value))]
    return subprocess.run(
        [sys.executable, "-E", "-s", "-B", "-X", "utf8", "-m", "desktop.bundle", "assemble",
         "--target", target, "--build-id", "test", *options],
        cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=90,
    )


def test_cross_target_is_rejected_before_reading_assets(build_paths, isolated_env):
    native = NATIVE_TARGETS.get((platform.system(), platform.machine().lower()))
    target = next(candidate for candidate in NATIVE_TARGETS.values() if candidate != native)

    completed = build(target, build_paths, isolated_env)

    assert completed.returncode != 0
    assert "requires a native" in completed.stderr
    assert target in completed.stderr
    assert not build_paths["version_dir"].exists()


def test_corrupt_python_archive_is_rejected_before_extraction(build_paths, isolated_env):
    target = NATIVE_TARGETS.get((platform.system(), platform.machine().lower()))
    if target is None:
        pytest.skip("No release archive for this machine")
    build_paths["cpython_archive"].write_bytes(b"damaged CPython archive")

    completed = build(target, build_paths, isolated_env)

    assert completed.returncode != 0
    assert "CPython archive SHA-256 mismatch" in completed.stderr
    assert not build_paths["version_dir"].exists()


@pytest.mark.parametrize("target", NATIVE_TARGETS.values())
def test_wheel_lock_has_application_extras_and_platform_dependencies(target):
    lock = json.loads(WHEEL_LOCK.read_text(encoding="utf-8"))
    wheels = [wheel for wheel in lock["wheels"] if target in wheel["targets"]]
    versions = {wheel["name"]: wheel["version"] for wheel in wheels}
    assert len(versions) == len(wheels)
    assert lock["python_version"] == json.loads(CPYTHON_LOCK.read_text(encoding="utf-8"))["version"]
    assert all(len(bytes.fromhex(wheel["sha256"])) == 32 for wheel in wheels)
    assert {
        "fastmcp", "langgraph", "langchain-core", "langchain-anthropic", "socksio", "greenlet",
        "httptools", "watchfiles", "websockets",
    } <= versions.keys()
    windows = target == "x86_64-pc-windows-msvc"
    assert ("colorama" in versions) == windows
    assert ("uvloop" in versions) != windows


@pytest.fixture
def native_assets(build_paths):
    assets = os.environ.get("AITEAM_TEST_BUNDLE_ASSETS")
    application = os.environ.get("AITEAM_TEST_BUNDLE_WHEEL")
    if not assets or not application:
        pytest.skip("Set AITEAM_TEST_BUNDLE_ASSETS and AITEAM_TEST_BUNDLE_WHEEL for native assembly")
    target = NATIVE_TARGETS[(platform.system(), platform.machine().lower())]
    pinned = json.loads(CPYTHON_LOCK.read_text(encoding="utf-8"))
    version, release = pinned["version"], pinned["release"]
    archive = Path(assets) / f"cpython-{version}+{release}-{target}-install_only_stripped.tar.gz"
    return target, {
        **build_paths,
        "cpython_archive": archive,
        "application_wheel": Path(application),
        "wheel_dir": Path(assets) / "wheels",
    }


@pytest.mark.parametrize("tampered", [False, True], ids=["missing", "tampered"])
def test_missing_or_tampered_locked_wheel_keeps_version_unpublished(native_assets, isolated_env, tmp_path, tampered):
    target, paths = native_assets
    wheels = tmp_path / "incomplete wheels"
    wheels.mkdir()
    lock = json.loads(WHEEL_LOCK.read_text(encoding="utf-8"))
    first = next(wheel["filename"] for wheel in lock["wheels"] if target in wheel["targets"])
    if tampered:
        wheel = shutil.copyfile(paths["wheel_dir"] / first, wheels / first)
        with wheel.open("ab") as stream:
            stream.write(b"tampered")

    completed = build(target, {**paths, "wheel_dir": wheels}, isolated_env)

    assert completed.returncode != 0
    assert ("Locked wheel SHA-256 mismatch" if tampered else "Missing locked wheel") in completed.stderr
    assert first in completed.stderr
    assert not paths["version_dir"].exists()


def test_incompatible_wheel_keeps_version_unpublished(native_assets, isolated_env, tmp_path):
    target, paths = native_assets
    wheel = paths["application_wheel"]
    incompatible = "win_amd64" if sys.platform != "win32" else "macosx_11_0_arm64"
    foreign_wheel = tmp_path / (wheel.name.rsplit("-", 3)[0] + f"-cp312-cp312-{incompatible}.whl")
    shutil.copyfile(wheel, foreign_wheel)

    completed = build(target, {**paths, "application_wheel": foreign_wheel}, isolated_env)

    assert completed.returncode != 0
    assert f"Wheel is incompatible with {target}: {foreign_wheel.name}" in completed.stderr
    assert not paths["version_dir"].exists()


def test_moved_version_runs_cli_and_dependencies_with_its_own_python(native_assets, isolated_env, tmp_path):
    target, paths = native_assets
    completed = build(target, paths, isolated_env)
    assert completed.returncode == 0, completed.stderr
    assert {path.name for path in paths["version_dir"].iterdir()} == {"python"}
    moved = paths["version_dir"].rename(tmp_path / "移动 后的 安装")
    prefix = moved / "python"
    python = prefix / ("python.exe" if sys.platform == "win32" else "bin/python3.12")

    project = tmp_path / "项目 工作区"
    poison = tmp_path / "外部 Python"
    project.mkdir()
    poison.mkdir()
    for directory in (project, poison):
        (directory / "aiteam.py").write_text("raise RuntimeError('imported external code')\n", encoding="utf-8")
    env = {**isolated_env, "PATH": str(poison), "VIRTUAL_ENV": str(poison),
           "PYTHONPATH": str(poison), "PYTHONHOME": str(poison), "PYTHONUSERBASE": str(poison)}

    code = """
import json, os, site, sqlite3, sys
import aiteam, fastmcp, greenlet, langchain_anthropic, psutil, pydantic_core, socksio, sqlalchemy
from langgraph.graph import END, START, StateGraph

app = StateGraph(dict)
app.add_node("increment", lambda state: {"value": state["value"] + 1})
app.add_edge(START, "increment")
app.add_edge("increment", END)
with sqlite3.connect(":memory:") as conn:
    value = conn.execute("SELECT 42").fetchone()[0]
print(json.dumps({"prefix": sys.prefix, "base_prefix": sys.base_prefix, "paths": sys.path,
                  "cwd": os.getcwd(), "application": aiteam.__file__, "value": value,
                  "graph": app.compile().invoke({"value": 41}), "user_site": site.ENABLE_USER_SITE}))
"""
    # Windows publishes an interpreter-specific ._pth that applies even to unflagged children.
    interpreter = [python, "-B", "-X", "utf8"]
    if sys.platform != "win32":
        interpreter.append("-I")
    result = subprocess.check_output(
        [*interpreter, "-c", code], cwd=project, env=env, timeout=30,
    )
    observed = json.loads(result)
    assert Path(observed["prefix"]).resolve() == Path(observed["base_prefix"]).resolve() == prefix.resolve()
    assert Path(observed["cwd"]).resolve() == project.resolve()
    assert Path(observed["application"]).resolve().is_relative_to(prefix.resolve())
    assert all(Path(path).resolve().is_relative_to(prefix.resolve()) for path in observed["paths"])
    assert observed["user_site"] is False
    assert observed["value"] == 42
    assert observed["graph"] == {"value": 42}
    help_page = subprocess.check_output(
        [*interpreter, "-m", "aiteam", "--help"], cwd=project, env=env, timeout=30,
    )
    assert b"Usage:" in help_page
    script = project / "本地脚本.py"
    script.write_text("import aiteam; print(aiteam.__file__)\n", encoding="utf-8")
    script_output = subprocess.check_output([*interpreter, script], cwd=project, env=env, timeout=30)
    assert Path(script_output.decode("utf-8").strip()).resolve().is_relative_to(prefix.resolve())
