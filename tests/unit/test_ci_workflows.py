"""The CI workflows keep the promises the release process leans on.

Read from .github/workflows (no GitHub run is involved): the light checks start on
every branch a release is pushed to, a release commit's run on master or main is
never cancelled or displaced by a later trigger, every push imports the package on
the oldest Python it supports, a serial diagnosis run installs what the parallel job
on the same Python installs, and the known load-sensitive tests run outside the full
matrix's gate, in a job whose failure stays visible but does not fail the run. The
public tag job publishes the VSIX with or without a selected desktop candidate.
"""

import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from testlib import script_module

from aiteam.desktop.downloads import names

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _push_branches(workflow: dict) -> list[str]:
    triggers = workflow.get("on", workflow.get(True)) or {}
    push = triggers.get("push") if isinstance(triggers, dict) else None
    return push.get("branches", []) if isinstance(push, dict) else []


def _matches(pattern: str, branch: str) -> bool:
    regex = "".join({"**": ".*", "*": "[^/]*"}.get(part, re.escape(part)) for part in re.split(r"(\*\*|\*)", pattern))
    return re.fullmatch(regex, branch) is not None


@pytest.mark.parametrize("branch", ["master", "main", "release/v1.18.0"])
def test_a_release_push_starts_the_ci_and_the_lint(branch):
    for name in ("ci.yml", "lint.yml"):
        assert any(_matches(pattern, branch) for pattern in _push_branches(_workflow(name))), (name, branch)


# Pinned as written: a swapped condition or a group shared again is a different string.
TRUNK = "(github.ref == 'refs/heads/master' || github.ref == 'refs/heads/main')"
RUN_GROUP = ("${{ github.workflow }}-${{ " + TRUNK
             + " && format('{0}-{1}', github.sha, github.run_id) || github.ref }}")
CANCEL_OFF_TRUNK = "${{ github.ref != 'refs/heads/master' && github.ref != 'refs/heads/main' }}"


def test_every_trunk_run_has_its_own_group_and_other_branches_cancel():
    """On master and main each run is alone in its group (the commit and the run id):
    nothing queues behind it or replaces it. Any other ref shares a group and a newer
    run cancels the older one."""
    concurrency = _workflow("ci.yml")["concurrency"]
    assert concurrency["group"] == RUN_GROUP
    assert concurrency["cancel-in-progress"] == CANCEL_OFF_TRUNK


def test_every_push_compiles_and_imports_the_package_on_the_oldest_supported_python():
    """The light checks run on every push, the private repository's included, which the full matrix (its
    3.11 job the first to run the tests there) does not: one of them imports the package on the Python
    requires-python names as the oldest, with the runtime dependencies only."""
    job = _workflow("ci.yml")["jobs"]["python-floor"]
    assert "if" not in job
    [setup] = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-python")]
    assert setup["with"]["python-version"] == script_module("check_package_imports").floor_version()
    runs = [step["run"] for step in job["steps"] if "run" in step]
    assert runs == ["pip install -e .", "python scripts/check_package_imports.py"]


def _unit_test_jobs() -> dict[str, dict]:
    jobs = {f"{file}:{name}": job for file in ("ci-full.yml", "serial-diagnosis.yml")
            for name, job in _workflow(file)["jobs"].items()}
    return {name: job for name, job in jobs.items()
            if any("pytest tests/unit/" in str(step.get("run", "")) for step in job.get("steps", []))}


def test_every_unit_test_job_installs_through_the_one_script():
    jobs = _unit_test_jobs()
    assert {"ci-full.yml:test", "ci-full.yml:python-matrix", "serial-diagnosis.yml:serial"} <= set(jobs)
    for name, job in jobs.items():
        installs = [step["run"] for step in job["steps"] if "pip install" in str(step.get("run", ""))
                    or "ci_test_env.sh" in str(step.get("run", ""))]
        assert len(installs) == 1 and installs[0].startswith("bash scripts/ci_test_env.sh "), (name, installs)
        assert "env" not in job, (name, "set the environment in scripts/ci_test_env.sh")


# The tests that start 48 processes or 48 calls at once (task e1133bf5). Run beside other files'
# time-bound tests on a 4-core runner, they pushed one over its budget: public run 50641838846,
# test job, test_codex_release_lifecycle [git-checkout], whose 15 s HTTP MCP preflight timed out.
# The full matrix runs them in a step of their own, one after another.
SATURATING = ("tests/integration/test_mcp_concurrency.py",
              "tests/integration/test_codex_runtime.py::test_48_competing_cold_helpers_launch_one_api")


def _named_and_deselected(args: list[str]) -> tuple[list[str], set[str]]:
    """The test paths a pytest call names, and those it deselects."""
    deselected = {args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--deselect"}
    named = [arg for i, arg in enumerate(args) if arg.startswith("tests/") and (i == 0 or args[i - 1] != "--deselect")]
    return named, deselected


def test_the_48_way_concurrency_tests_run_in_a_step_of_their_own():
    calls = _pytest_calls(_workflow("ci-full.yml")["jobs"]["test"])
    [own] = [args for args in calls if set(_named_and_deselected(args)[0]) & set(SATURATING)]
    assert sorted(_named_and_deselected(own)[0]) == sorted(SATURATING)
    assert own[own.index("-n") + 1] == "0"
    for args in calls:
        if args is own:
            continue
        named, deselected = _named_and_deselected(args)
        for test in SATURATING:
            file = test.partition("::")[0]
            assert file not in named or test in deselected, (test, args)
    # A renamed test would leave the deselection above matching nothing: each still collects.
    collected = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                                *SATURATING], cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert collected.returncode == 0, collected.stdout[-2000:] + collected.stderr[-2000:]
    assert SATURATING[1] in collected.stdout.splitlines()


# The known load-sensitive tests: each has been red on a GitHub runner, and only by the hook
# client's 1.5 s timeout running out (timeout_after_send; runner load is the likely cause).
# The full matrix leaves them out of its gating jobs and runs them in a job of their own
# that does not fail the run (task 8a4a7cbf).
# Adding a test here takes it out of the gate, so it needs a run that shows it.
PAIRING = "tests/unit/api/test_hook_tool_pairing_e2e.py"
LOAD_SENSITIVE = {
    # Public runs 47360434885 and 47774704633: the hook client timed out (timeout_after_send).
    # The [api] cases of the parametrized ones keep the same assertions in the gate.
    f"{PAIRING}::test_interleaved_calls_of_the_same_tool_pair_by_id[client]",
    f"{PAIRING}::test_calls_without_tool_use_id_still_pair[client]",
    "tests/unit/api/test_hook_replay_e2e.py::test_refused_event_is_replayed_once_the_api_is_back",
    # Private ci/** run 47141732175: the same timeout_after_send.
    f"{PAIRING}::test_interrupted_call_is_marked_so",
    f"{PAIRING}::test_a_failure_whose_kept_fields_are_over_the_limit_sends_its_skeleton[client]",
    "tests/unit/hooks/test_hook_delivery_e2e.py::test_client_error_is_classified_as_4xx",
}
LISTED_FILES = {test.split("::")[0] for test in LOAD_SENSITIVE}
MARK = "load_sensitive"
ROOT = WORKFLOWS.parents[1]
TASK_ID = re.compile(r"\b[0-9a-f]{8}\b")
SELECTING_JOB = "ci-full.yml:load-sensitive"
# Workflow pytest runs that keep the load-sensitive tests on purpose.
UNFILTERED = {
    # Started by hand to tell a failure from files sharing cores from one that is not:
    # leaving these out would hide the very tests it is for.
    "serial-diagnosis.yml:serial",
}
# Runs whose pytest is reached through a script, with the one test file it runs: I19
# (scripts/check_codex_fixtures.py) runs that file unfiltered.
FIXED_SCOPE = {"ci.yml:invariants": ("scripts/check_codex_fixtures.py", "tests/unit/test_codex_fixtures.py")}


def test_the_mark_is_registered():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(marker.startswith(f"{MARK}:") for marker in markers), markers


def test_the_mark_appears_only_in_the_listed_files_each_time_under_its_task():
    """Any use of the mark, in whatever form (a decorator, pytest.param marks, a module
    pytestmark over several lines, a conftest hook), sits in a listed file, with the
    comment block right above it naming a task."""
    for path in sorted((ROOT / "tests").rglob("*.py")):
        if path == Path(__file__).resolve():
            continue
        source = path.read_text(encoding="utf-8")
        if MARK not in source:
            continue
        relative = path.relative_to(ROOT).as_posix()
        assert relative in LISTED_FILES, relative
        lines = source.splitlines()
        for number, line in enumerate(lines):
            if f"mark.{MARK}" not in line or line.lstrip().startswith("#"):
                continue
            above = number - 1
            while above >= 0 and lines[above].lstrip().startswith("#"):
                above -= 1
            assert TASK_ID.search("\n".join(lines[above + 1:number])), (relative, number + 1)


def _pytest_calls(job: dict) -> list[list[str]]:
    """The arguments after `pytest` of each call in the job's steps, shell comments dropped."""
    calls = []
    for step in job.get("steps", []):
        run = str(step.get("run", ""))
        if "pytest" not in run:
            continue
        tokens = shlex.split(run, comments=True)
        if "pytest" in tokens:
            calls.append(tokens[tokens.index("pytest") + 1:])
    return calls


def _marker_expression(args: list[str]) -> str | None:
    return args[args.index("-m") + 1] if "-m" in args else None


def _all_jobs() -> dict[str, dict]:
    return {f"{path.name}:{name}": job for path in sorted(WORKFLOWS.glob("*.yml"))
            for name, job in (_workflow(path.name).get("jobs") or {}).items()}


def test_every_gating_pytest_run_leaves_the_load_sensitive_tests_out():
    jobs = _all_jobs()
    assert {SELECTING_JOB, *UNFILTERED} <= set(jobs)
    for name, job in jobs.items():
        if name == SELECTING_JOB or name in UNFILTERED:
            continue
        for args in _pytest_calls(job):
            assert _marker_expression(args) == f"not {MARK}", (name, args)


def test_the_load_sensitive_job_runs_all_of_them_and_cannot_fail_the_run():
    jobs = _all_jobs()
    job = jobs[SELECTING_JOB]
    [args] = _pytest_calls(job)
    assert _marker_expression(args) == MARK
    narrowing = [arg for arg in args if arg.split("=")[0] in ("-k", "--deselect", "--ignore", "--ignore-glob")]
    assert narrowing == [], narrowing
    # What the job collects, collected here once: exactly the list.
    paths = [arg for arg in args if arg.startswith("tests")]
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "-m", MARK, *paths], cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert collected.returncode == 0, collected.stdout[-2000:] + collected.stderr[-2000:]
    assert {line for line in collected.stdout.splitlines() if "::" in line} == LOAD_SENSITIVE
    assert job["continue-on-error"] is True
    # The same Python versions as the unit test jobs whose gate it stands outside of.
    versions = {"3.12", *jobs["ci-full.yml:python-matrix"]["strategy"]["matrix"]["python"]}
    assert set(job["strategy"]["matrix"]["python"]) == versions
    assert job["strategy"]["fail-fast"] is False


def test_pytest_reached_through_a_script_runs_a_fixed_file_without_listed_tests():
    jobs = _all_jobs()
    for name, (script, test_file) in FIXED_SCOPE.items():
        assert any("check_invariants.sh" in str(step.get("run", "")) for step in jobs[name]["steps"]), name
        source = (ROOT / script).read_text(encoding="utf-8")
        assert script in (ROOT / "scripts" / "check_invariants.sh").read_text(encoding="utf-8")
        tests = re.search(r'^TESTS = ROOT / (.+)$', source, re.M).group(1)
        assert "/".join(re.findall(r'"([^"]+)"', tests)) == test_file, tests
        assert test_file not in LISTED_FILES


@pytest.mark.parametrize("selected", [False, True], ids=["vsix-only", "with-desktop"])
def test_public_tag_release_includes_the_vsix_and_any_selected_desktop_assets(tmp_path, monkeypatch, selected):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("The release runner uses Bash")

    release = _workflow("release.yml")["jobs"]["release"]
    publish = next(step for step in release["steps"] if "gh release create" in step.get("run", ""))
    runner_temp = tmp_path / "runner temp"
    candidate = runner_temp / "candidate"
    candidate.mkdir(parents=True)
    tag = "v2.0.0"
    vsix = runner_temp / release["env"]["VSIX_NAME"]
    vsix.touch()
    desktop_assets = [candidate / name for name in names(tag[1:])]
    for asset in desktop_assets:
        asset.touch()

    monkeypatch.setenv("TAG", tag)
    monkeypatch.setenv("REPO", "example/team")
    monkeypatch.setenv("RUNNER_TEMP", runner_temp.as_posix())
    monkeypatch.setenv("VSIX_NAME", vsix.name)
    monkeypatch.setenv("DESKTOP", str(selected).lower())
    monkeypatch.setenv("TITLE", "v2.0.0 - Example")
    monkeypatch.setenv("NOTES_FILE", (runner_temp / "release notes.md").as_posix())

    # Exercise the workflow's shell with a local gh stand-in. No release is created.
    fake_gh = r'gh() { printf "%s\n" "$@"; }'
    result = subprocess.run(
        [bash, "-ec", f"{fake_gh}\n{publish['run']}"],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    command = result.stdout.splitlines()
    assert command[:3] == ["release", "create", tag]
    assert "--verify-tag" in command
    assert command.count(vsix.as_posix()) == 1
    actual_desktop = {asset for asset in command if asset.startswith(candidate.as_posix() + "/")}
    expected_desktop = {asset.as_posix() for asset in desktop_assets} if selected else set()
    assert actual_desktop == expected_desktop
