"""Suite startup keeps temporary Git writes in the fixture repository."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WRITE_INNER_REPO = """
import runpy
import subprocess
import sys
from pathlib import Path

runpy.run_path(sys.argv[1])
note = Path(sys.argv[2], "note.txt")
note.write_text("fixture file", encoding="utf-8")
for args in (
    ["init", "-q"],
    ["config", "user.email", "test@example.com"],
    ["config", "user.name", "Test"],
    ["add", note.name],
):
    subprocess.run(["git", *args], cwd=note.parent, check=True)
"""


@pytest.mark.parametrize(("variable", "target"), [
    pytest.param("GIT_DIR", ".git", id="git-dir"),
    pytest.param("GIT_COMMON_DIR", ".git", id="common-dir"),
    pytest.param("GIT_CONFIG", ".git/config", id="config-file"),
    pytest.param("GIT_WORK_TREE", ".", id="work-tree"),
    pytest.param("GIT_INDEX_FILE", ".git/index", id="index-file"),
    pytest.param("GIT_OBJECT_DIRECTORY", ".git/objects", id="object-directory"),
])
def test_suite_git_writes_stay_in_the_fixture_repo(tmp_path, variable, target):
    outer = tmp_path / "outer"
    inner = tmp_path / "inner"
    outer.mkdir()
    inner.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / name) for name in ("src", "tests"))
    subprocess.run(["git", "init", "-q"], cwd=outer, env=env, check=True)
    outer_git = outer / ".git"
    outer_config = outer_git / "config"
    before = outer_config.read_bytes()

    result = subprocess.run(
        [sys.executable, "-c", WRITE_INNER_REPO, str(ROOT / "tests" / "conftest.py"), str(inner)],
        cwd=outer, env=env | {variable: str(outer / target)}, capture_output=True, text=True, timeout=30,
    )

    assert outer_config.read_bytes() == before
    assert not (outer_git / "index").exists()
    assert not any((outer_git / "objects").glob("[0-9a-f][0-9a-f]/*"))
    assert result.returncode == 0, result.stderr
    identity = subprocess.check_output(
        ["git", "config", "--file", str(inner / ".git" / "config"), "--get-regexp", r"^user\."],
        cwd=inner, env=env, text=True,
    )
    assert set(identity.splitlines()) == {"user.email test@example.com", "user.name Test"}
