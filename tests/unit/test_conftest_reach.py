"""A conftest's fixtures reach every test below it, however the file arguments are ordered.

Related-test runs pass an explicit file list, and such a list often steps into a
directory, out to a file directly in its parent, and back in:

    tests/unit/api/a.py  tests/unit/b.py  tests/unit/api/c.py

pytest 9.1.0 and 9.1.1 collect the parent a second time for the middle file and build
fresh nodes for its subdirectories, while a conftest's fixtures stay bound to the first
node of its directory. Every test collected under the fresh node then loses that
conftest: its autouse fixtures silently, the others as "fixture 'x' not found"
(pytest-dev/pytest#14635, fixed in 9.2.0; minversion in pyproject.toml). A whole-suite
run never hits it, which is why it only ever showed up in related-test runs.

The run below builds the directory shapes this layout has (a package under a plain
directory like tests/integration, a package under a package like tests/unit/api, a
plain directory under a package like tests/unit/cli), puts a conftest in each, and
interleaves the arguments that way under this repository's own pytest settings.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# shape name -> (parent directory, whether the shape directory is a package)
SHAPES = {
    "package_under_directory": ("tests", True),
    "package_under_package": ("tests/unit", True),
    "directory_under_package": ("tests/unit", False),
}

CONFTEST = '''import pytest


@pytest.fixture(autouse=True)
def shape_autouse(monkeypatch):
    monkeypatch.setenv("CONFTEST_REACH_AUTOUSE", "{shape}")


@pytest.fixture()
def shape_fixture():
    return "{shape}"
'''

# Each test file gets a name of its own: modules in a plain directory are imported by
# their bare file name, so two test_first.py would collide.
TESTS_BELOW = '''import os


def test_named_fixture(shape_fixture):
    assert shape_fixture == "{shape}"


def test_autouse_fixture():
    assert os.environ.get("CONFTEST_REACH_AUTOUSE") == "{shape}"
'''


def _repo_pytest_settings() -> str:
    """This repository's [tool.pytest.ini_options], so the run uses the same settings."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = pyproject["tool"]["pytest"]["ini_options"]
    # JSON strings, lists of strings and booleans are valid TOML values.
    return "[tool.pytest.ini_options]\n" + "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in options.items()
    )


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_tree(root: Path) -> list[str]:
    """Lay out the shapes and return the interleaved argument list."""
    _write(root / "pyproject.toml", _repo_pytest_settings())
    _write(root / "tests/conftest.py")  # as here: a top conftest in a plain directory
    _write(root / "tests/unit/__init__.py")
    args: list[str] = []
    for shape, (parent, is_package) in SHAPES.items():
        directory = f"{parent}/{shape}"
        if is_package:
            _write(root / directory / "__init__.py")
        _write(root / directory / "conftest.py", CONFTEST.format(shape=shape))
        first, second = (f"{directory}/test_{shape}_{n}.py" for n in ("first", "second"))
        beside = f"{parent}/test_beside_{shape}.py"
        _write(root / first, TESTS_BELOW.format(shape=shape))
        _write(root / second, TESTS_BELOW.format(shape=shape))
        _write(root / beside, "def test_beside():\n    pass\n")
        args += [first, beside, second]
    return args


def _min_version(requirement: str) -> str | None:
    match = re.fullmatch(r"pytest\s*>=\s*([\w.]+)", requirement.strip())
    return match.group(1) if match else None


def test_dev_dependency_floor_matches_minversion():
    """The dev extra must not install a pytest that minversion then refuses to run."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    minversion = pyproject["tool"]["pytest"]["ini_options"]["minversion"]
    floors = [
        _min_version(req)
        for req in pyproject["project"]["optional-dependencies"]["dev"]
        if re.match(r"pytest\s*[<>=!~]", req)
    ]
    assert floors == [minversion]


def test_conftest_fixtures_reach_tests_when_file_arguments_leave_and_reenter_a_directory(tmp_path):
    args = _build_tree(tmp_path)
    # Variables that would change what the inner run collects or how it prints.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PY_COLORS", "FORCE_COLOR"}
    }
    result = subprocess.run(
        # minversion=0: on an affected pytest the run must reach collection and fail on
        # the fixtures, not stop at the version gate copied from pyproject.toml.
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "minversion=0",
         "--color=no", "-q", "-rfE", *args],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    output = result.stdout + result.stderr
    expected = len(SHAPES) * 5  # two tests in each of two files below, one beside
    assert result.returncode == 0, output
    assert re.search(rf"^{expected} passed\b", result.stdout, re.MULTILINE), output
