"""A test id over the limit fails collection without being printed (invariant I39).

pytest 9.2 already shortens one str or bytes value over 100 characters to argname+index,
but not an explicit id, nor an id joined from several values, nor a short non-ASCII value
that escaping multiplies (one CJK character becomes six). The inner runs load the guard the
way this suite does, as a plugin from tests/, in a scratch directory of their own.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import id_length_guard

TESTS = Path(__file__).resolve().parents[1]
HEAD = "test_ids.py::test_param["  # node id of the param test below, before the id
PARAM_TEST = '''import pytest


@pytest.mark.parametrize("value", [pytest.param(1, id="{id}")])
def test_param(value):
    assert value
'''
FIXTURE_TEST = '''import pytest


class TestHolder:
    @pytest.fixture(params=[1], ids=["{id}"])
    def value(self, request):
        return request.param

    def test_fixture(self, value):
        assert value
'''
ESCAPED_TEST = '''import pytest


@pytest.mark.parametrize("value", ["\u4e2d" * 100])
def test_escaped(value):
    assert value
'''


def _run(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PY_COLORS", "FORCE_COLOR"}}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS), env.get("PYTHONPATH")]))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "id_length_guard", "-p", "no:cacheprovider", "--color=no",
         "-v", *args],
        cwd=directory, env=env, capture_output=True, text=True, timeout=120,
    )


def _id(id_length: int) -> str:
    """The explicit id that makes the param test's node id this long."""
    return "x" * (id_length - len(HEAD) - 1)


def test_the_suite_registers_the_guard(request):
    assert request.config.pluginmanager.is_registered(id_length_guard)


def test_an_id_at_the_limit_passes(tmp_path):
    (tmp_path / "test_ids.py").write_text(PARAM_TEST.format(id=_id(id_length_guard.LIMIT)), encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_an_id_over_the_limit_fails_collection_and_is_not_printed(tmp_path):
    long_id = "y" * 65537
    (tmp_path / "test_ids.py").write_text(PARAM_TEST.format(id=_id(id_length_guard.LIMIT + 1)), encoding="utf-8")
    (tmp_path / "test_fixture_ids.py").write_text(FIXTURE_TEST.format(id=long_id), encoding="utf-8")
    (tmp_path / "test_escaped_ids.py").write_text(ESCAPED_TEST, encoding="utf-8")
    result = _run(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    for name in ("test_ids.py", "test_fixture_ids.py", "test_escaped_ids.py"):
        assert f"ERROR collecting {name}" in output, output
    assert f"{id_length_guard.LIMIT + 1} chars: {HEAD}" in output, output
    assert long_id[:id_length_guard.SHOWN + 1] not in output
    assert "passed" not in output


def test_an_xdist_run_reports_the_same_collection_error(tmp_path):
    """Workers collect: the guard's error must reach the controller as a collection error,
    not as an internal error that quotes the whole id (two workers, to have workers at all)."""
    long_id = "z" * 65537
    (tmp_path / "test_ids.py").write_text(PARAM_TEST.format(id=long_id), encoding="utf-8")
    result = _run(tmp_path, "-n", "2")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "ERROR collecting test_ids.py" in output and "INTERNALERROR" not in output, output
    assert long_id[:id_length_guard.SHOWN + 1] not in output
