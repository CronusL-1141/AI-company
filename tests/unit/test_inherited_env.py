"""The environment a test run is started from reaches neither the tests nor what they start.

tests/conftest.py drops the caller's settings of the code under test (XDG base directories,
AITEAM_* other than the test inputs) before the first aiteam import, so a run from a shell or
box that carries them behaves like one from a clean terminal. The scheduler's variables for the
runner itself (PYTEST_ADDOPTS, PYTEST_PLUGINS, TESTLOCK_*, RT_*) must outlive loading, since
xdist workers and testlock's slot plugin read them then, and are hidden only while a test runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from testlib import inherited_settings, runner_variables

ROOT = Path(__file__).resolve().parents[2]

# This module is imported after tests/conftest.py has loaded: what the runner could still read then.
_NAMES_AT_LOAD = sorted(os.environ)

#: Where test_what_a_test_sees writes what it saw, when set. An AITEAM_TEST_* name: a test
#: input, which the conftest keeps.
REPORT_ENV = "AITEAM_TEST_INHERITED_ENV_REPORT"


def test_what_a_test_sees():
    seen = {
        "runner_at_load": runner_variables(_NAMES_AT_LOAD),
        "settings_in_test": inherited_settings(os.environ),
        "runner_in_test": runner_variables(os.environ),
    }
    if os.environ.get(REPORT_ENV):
        Path(os.environ[REPORT_ENV]).write_text(json.dumps(seen), encoding="utf-8")
    assert seen["runner_in_test"] == []


def test_a_callers_settings_are_dropped_and_runner_variables_kept_through_loading(tmp_path):
    report = tmp_path / "seen.json"
    settings = {
        "XDG_STATE_HOME": str(tmp_path / "caller-state"),
        "XDG_CACHE_HOME": str(tmp_path / "caller-cache"),
        "AITEAM_API_URL": "http://192.0.2.1:9",
    }
    runner = {
        "PYTEST_ADDOPTS": "-p no:cacheprovider",
        "TESTLOCK_INHERITED_ENV_PROBE": "1",
        "RT_INHERITED_ENV_PROBE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q",
         f"{Path(__file__).resolve().relative_to(ROOT)}::test_what_a_test_sees"],
        cwd=ROOT, env={**os.environ, **settings, **runner, REPORT_ENV: str(report)},
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert set(runner) <= set(seen["runner_at_load"])
    assert not set(settings) & set(seen["settings_in_test"])
    assert seen["runner_in_test"] == []
