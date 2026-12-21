"""Every test runs without production's time limits; a test of a limit asks for them back.

tests/conftest.py applies testlib.unhurried to each test that does not ask for the
``production_limits`` fixture. In the test process the named and inline limits are at least
UNHURRIED_S; a hook script the test starts keeps time HOOK_SLOWDOWN times slower
(tests/unhurried_hook.py), and waits for the API as long as production does only when started
inside production_socket_timeouts(). These cases pin both halves and the ways back.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys

import pytest
from testlib import HOOK_SLOWDOWN, NAMED_LIMITS, UNHURRIED_S, production_socket_timeouts, unhurried_command

# What a hook sees of its clock: how far its monotonic clock moves in a 0.1 s sleep and the real
# time around that read, its alarm timer right after setting it to 5 s and a socket's timeout
# set to 0.5 s, its argv, path and name. A busy machine only makes the real time longer.
PROBE = '''
import json, signal, socket, sys, time
real, clock = time.perf_counter(), time.monotonic()
time.sleep(0.1)
clock = time.monotonic() - clock
seen = {"clock_s": clock, "real_s": time.perf_counter() - real}
if hasattr(signal, "setitimer"):
    signal.setitimer(signal.ITIMER_REAL, 5)
    seen["alarm_s"] = signal.getitimer(signal.ITIMER_REAL)[0]
    signal.setitimer(signal.ITIMER_REAL, 0)
probe = socket.socket()
probe.settimeout(0.5)
seen["socket_timeout_s"] = probe.gettimeout()
probe.settimeout(None)
seen["socket_unlimited"] = probe.gettimeout()
probe.close()
seen.update(argv=sys.argv, path0=sys.path[0], name=__name__)
print(json.dumps(seen))
'''


def _limits() -> dict[tuple[str, str], float]:
    return {(module, name): getattr(importlib.import_module(module), name) for module, name in NAMED_LIMITS}


def _notice_limits() -> list[float]:
    from aiteam.services.notices import detectors, ledger

    return [type(detector).timeout_s for detector in detectors.REGISTRY] + list(ledger.DEADLINE_S.values())


@pytest.fixture
def hooks(tmp_path):
    """A hooks folder (it holds hook_core.py) with the probe in it."""
    folder = tmp_path / "hooks"
    folder.mkdir()
    (folder / "hook_core.py").write_text("", encoding="utf-8")
    (folder / "probe.py").write_text(PROBE, encoding="utf-8")
    return folder


def _probe(hooks) -> dict:
    proc = subprocess.run([sys.executable, str(hooks / "probe.py"), "PostToolUse"],
                          capture_output=True, text=True, timeout=30, check=True)
    seen = json.loads(proc.stdout)
    assert seen["argv"] == [str(hooks / "probe.py"), "PostToolUse"]
    assert (seen["path0"], seen["name"]) == (str(hooks), "__main__")
    assert seen["socket_unlimited"] is None
    return seen


def test_a_test_runs_with_the_limits_of_the_test_process_lifted():
    assert set(_limits().values()) == {UNHURRIED_S}
    assert set(_notice_limits()) == {UNHURRIED_S}


def _assert_slow_clock(seen: dict) -> None:
    assert 0.099 <= seen["clock_s"] * HOOK_SLOWDOWN <= seen["real_s"] * (1 + 1e-6)
    if "alarm_s" in seen:
        assert 5 < seen["alarm_s"] <= 5 * HOOK_SLOWDOWN


def test_a_hook_a_test_starts_keeps_time_hook_slowdown_times_slower(hooks):
    seen = _probe(hooks)
    _assert_slow_clock(seen)
    assert seen["socket_timeout_s"] == pytest.approx(0.5 * HOOK_SLOWDOWN)


def test_a_hook_started_inside_production_socket_timeouts_waits_for_the_api_as_production_does(hooks):
    with production_socket_timeouts():
        seen = _probe(hooks)
    _assert_slow_clock(seen)
    assert seen["socket_timeout_s"] == 0.5
    assert _probe(hooks)["socket_timeout_s"] == pytest.approx(0.5 * HOOK_SLOWDOWN)


def test_production_limits_gives_a_test_production_values(hooks, production_limits):
    assert all(value < UNHURRIED_S for value in _limits().values())
    assert all(value < UNHURRIED_S for value in _notice_limits())
    seen = _probe(hooks)
    assert 0.099 <= seen["clock_s"] <= seen["real_s"] * (1 + 1e-6)
    assert seen["socket_timeout_s"] == 0.5
    if "alarm_s" in seen:
        assert 0 < seen["alarm_s"] <= 5


@pytest.mark.parametrize("command", [
    ["git", "status"],
    [sys.executable, "-c", "print(1)"],
    [sys.executable, "scripts/check_invariants.py"],  # no hook_core.py beside it
    "python3 hooks/probe.py",  # a shell line is left to the shell
], ids=["other-program", "python-code", "other-script", "shell-line"])
def test_only_a_hook_script_run_by_python_moves_onto_the_slow_clock(command):
    assert unhurried_command(command) is command


def test_a_relative_hook_script_is_found_from_where_it_starts(hooks):
    command = [sys.executable, "hooks/probe.py", "Stop"]
    assert unhurried_command(command) is command
    lifted = unhurried_command(command, cwd=hooks.parent)
    assert lifted[0] == sys.executable and lifted[1].endswith("unhurried_hook.py")
    assert lifted[2:] == [str(HOOK_SLOWDOWN), str(HOOK_SLOWDOWN), "hooks/probe.py", "Stop"]
