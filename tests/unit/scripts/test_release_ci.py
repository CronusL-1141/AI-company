"""A release commit's CI verdicts (scripts/release_ci.py, release step "公开仓 CI"), read through a
stand-in for gh that filters and answers the way gh does: rows and jobs shaped like the
real `gh run list/view --json` output, logs like `gh run view --job ID --log`."""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_ci.py"
_spec = importlib.util.spec_from_file_location("release_ci_under_test", SCRIPT)
release_ci = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = release_ci
_spec.loader.exec_module(release_ci)

REPO = "owner/name"
SHA = "8e910e80eb444880cedadc5d29f574c4b7d0267f"
CI = "AI Team OS CI"
LISTED = "tests/unit/api/test_hook_tool_pairing_e2e.py::test_interleaved_calls_of_the_same_tool_pair_by_id[client]"
OTHER_LISTED = "tests/unit/hooks/test_hook_delivery_e2e.py::test_client_error_is_classified_as_4xx"
LOAD_JOB = "full / load-sensitive tests, not gating (Python 3.12)"
# The fields gh offers (`gh run list --json` / `gh run view --json` with none given).
LIST_FIELDS = {"attempt", "conclusion", "createdAt", "databaseId", "displayTitle", "event", "headBranch",
               "headSha", "name", "number", "startedAt", "status", "updatedAt", "url", "workflowDatabaseId",
               "workflowName"}
VIEW_FIELDS = LIST_FIELDS | {"jobs"}


def _run(run_id: int, *, conclusion: str | None = "success", status: str = "completed", event: str = "push",
         branch: str = "master", sha: str = SHA, workflow: str = CI, created: str = "2026-12-19T10:00:00Z") -> dict:
    return {"attempt": 1, "conclusion": conclusion or "", "createdAt": created, "databaseId": run_id,
            "displayTitle": "release: v1.0.0", "event": event, "headBranch": branch, "headSha": sha,
            "name": workflow, "number": run_id % 1000, "startedAt": created, "status": status,
            "updatedAt": created, "url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            "workflowDatabaseId": 7, "workflowName": workflow}


def _job(job_id: int, name: str, conclusion: str = "success", failed_step: str | None = None,
         started: bool = True) -> dict:
    steps = [{"completedAt": "2026-12-19T10:05:00Z", "conclusion": "success", "name": "Set up job", "number": 1,
              "startedAt": "2026-12-19T10:01:00Z", "status": "completed"}]
    if failed_step:
        steps.append({**steps[0], "conclusion": "failure", "name": failed_step, "number": 2})
    return {"completedAt": "2026-12-19T10:05:00Z", "conclusion": conclusion, "databaseId": job_id, "name": name,
            "startedAt": "2026-12-19T10:01:00Z", "status": "completed", "steps": steps if started else [],
            "url": f"https://github.com/{REPO}/actions/runs/1/job/{job_id}"}


class FakeGh:
    """gh run list (filtered by every flag given, newest first) and gh run view; refuses what gh
    refuses: another repository, unknown JSON fields, runs and jobs it does not have."""

    def __init__(self, runs: list[dict], jobs: dict[int, list[dict]] | None = None,
                 logs: dict[int, str] | None = None, errors: dict[str, str] | None = None):
        self.runs, self.jobs, self.logs, self.errors = runs, jobs or {}, logs or {}, errors or {}

    def __call__(self, args: list[str]) -> str:
        parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
        for flag in ("-R", "-b", "-c", "-e", "-w", "--json", "--job"):
            parser.add_argument(flag)
        parser.add_argument("-L", type=int, default=20)
        parser.add_argument("--log", action="store_true")
        parser.add_argument("run_id", nargs="?", type=int)
        command, options = args[:2], parser.parse_args(args[2:])
        if options.R != REPO:
            raise release_ci.GhError(f"GraphQL: Could not resolve to a Repository with the name '{options.R}'.")
        if command == ["run", "list"]:
            return self._list(options)
        assert command == ["run", "view"], args
        if options.log:
            if int(options.job) not in self.logs:
                raise release_ci.GhError("HTTP 404: Not Found")
            return self.logs[int(options.job)]
        if options.run_id not in self.jobs:
            raise release_ci.GhError("HTTP 404: Not Found")
        return json.dumps(_fields({"jobs": self.jobs[options.run_id]}, options.json, VIEW_FIELDS))

    def _list(self, options: argparse.Namespace) -> str:
        if options.w in self.errors:
            raise release_ci.GhError(self.errors[options.w])
        wanted = {"headBranch": options.b, "headSha": options.c, "event": options.e, "workflowName": options.w}
        rows = [run for run in self.runs if all(value is None or run[key] == value for key, value in wanted.items())]
        rows.sort(key=lambda run: run["createdAt"], reverse=True)
        return json.dumps([_fields(run, options.json, LIST_FIELDS) for run in rows[:options.L]])


def _fields(row: dict, requested: str, offered: set[str]) -> dict:
    names = requested.split(",")
    unknown = set(names) - offered
    if unknown:
        raise release_ci.GhError(f"Unknown JSON field: {sorted(unknown)[0]!r}")
    return {name: row[name] for name in names}


def _verdicts(tmp_path: Path, capsys, gh: FakeGh, *workflows: str, wait: str = "0") -> tuple[int, dict[str, dict], str]:
    out = tmp_path / "ci.json"
    argv = ["release_ci.py", "--repo", REPO, "--sha", SHA, "--json", str(out), "--wait", wait]
    for workflow in workflows or (CI,):
        argv += ["--workflow", workflow]
    code = release_ci.main(argv, gh=gh)
    written = json.loads(out.read_text(encoding="utf-8"))
    return code, {entry["workflow"]: entry for entry in written["workflows"]}, capsys.readouterr().out


def _log(*lines: str) -> str:
    """As `gh run view --job ID --log` prints it: job, step, timestamped line; a BOM on the first."""
    stamped = [f"{LOAD_JOB}\tUNKNOWN STEP\t2026-12-07T12:52:{index % 60:02d}.1234567Z {line}"
               for index, line in enumerate(lines)]
    stamped[0] = stamped[0].replace("\t2026", "\t\ufeff2026", 1)
    return "\n".join(stamped) + "\n"


def _verbose_failure(test: str, message: str, *, passed: str = OTHER_LISTED) -> list[str]:
    head = test.split("::", 1)[1]
    return [f"{test} ", f"[gw0] [ 50%] FAILED {test} ", f"{passed} ", f"[gw0] [100%] PASSED {passed} ",
            "=" * 35 + " FAILURES " + "=" * 35, f"{'_' * 10} {head} {'_' * 10}",
            "[gw0] linux -- Python 3.12.16 /opt/hostedtoolcache/Python/3.12.16/x64/bin/python",
            "tests/unit/api/test_hook_tool_pairing_e2e.py:128: in hook",
            '    assert "post_failed" not in proc.stderr, proc.stderr', f"E   AssertionError: {message}"]


TIMEOUT = "[aiteam-hook] SessionStart: post_failed cls=timeout_after_send status=- - timed out"
VERBOSE_END = ["=" * 31 + " warnings summary " + "=" * 31,
               "- generated xml file: /home/runner/work/x/x/junit/load-sensitive.xml -"]


def _green_run_with_load_job(log: str | None) -> FakeGh:
    load = _job(31, LOAD_JOB, "failure", "Run the load-sensitive tests") if log else _job(31, LOAD_JOB)
    return FakeGh([_run(1)], {1: [_job(30, "full / test"), load]}, {31: log} if log else {})


def test_a_green_run_passes_and_lands_in_the_json_file(tmp_path, capsys):
    gh = FakeGh([_run(1), _run(2, workflow="Lint")], {1: [_job(30, "full / test"), _job(31, LOAD_JOB)],
                                                      2: [_job(40, "ruff")]})
    code, verdicts, out = _verdicts(tmp_path, capsys, gh, CI, "Lint")
    assert code == 0, out
    assert verdicts[CI]["verdict"] == verdicts["Lint"]["verdict"] == "pass"
    assert verdicts[CI]["run_id"] == 1 and verdicts[CI]["url"].endswith("/actions/runs/1")
    assert verdicts[CI]["failed_jobs"] == []
    assert [(entry["name"], entry["verdict"]) for entry in verdicts[CI][release_ci.LOAD_KEY]] == [(LOAD_JOB, "pass")]


def test_no_run_is_not_triggered_never_a_pass(tmp_path, capsys):
    code, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh([]))
    assert (code, verdicts[CI]["verdict"], verdicts[CI]["run_id"]) == (1, "not_triggered", None)


DECOYS = {"a scheduled run": {"event": "schedule"}, "another branch": {"branch": "release/v1.0.0"},
          "another commit": {"sha": "0" * 40}}


@pytest.mark.parametrize("decoy", DECOYS.values(), ids=DECOYS.keys())
def test_green_runs_of_another_event_branch_or_commit_do_not_count(tmp_path, capsys, decoy):
    later = [_run(100 + n, created=f"2026-12-2{n}T00:00:00Z", **decoy) for n in range(5)]
    code, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh(later))
    assert (code, verdicts[CI]["verdict"]) == (1, "not_triggered")

    red = _run(1, conclusion="failure")
    gh = FakeGh(later + [red], {1: [_job(30, "full / test", "failure", "Run unit tests")]})
    code, verdicts, _ = _verdicts(tmp_path, capsys, gh)
    assert (code, verdicts[CI]["verdict"], verdicts[CI]["run_id"]) == (1, "fail", 1)


def test_a_red_run_fails_with_its_failed_jobs_steps_and_links(tmp_path, capsys):
    jobs = [_job(30, "invariants"), _job(31, "full / test", "failure", "Run unit tests"),
            _job(32, "full / desktop / native (x86_64-apple-darwin)", "failure", "Build the desktop app"),
            _job(33, "full / windows", "skipped", started=False)]
    code, verdicts, out = _verdicts(tmp_path, capsys, FakeGh([_run(1, conclusion="failure")], {1: jobs}))
    assert (code, verdicts[CI]["verdict"]) == (1, "fail")
    assert verdicts[CI]["failed_jobs"] == [
        {"name": "full / test", "steps": ["Run unit tests"], "desktop": False, "url": jobs[1]["url"]},
        {"name": "full / desktop / native (x86_64-apple-darwin)", "steps": ["Build the desktop app"],
         "desktop": True, "url": jobs[2]["url"]}]
    assert "failed job [desktop]: full / desktop / native (x86_64-apple-darwin)" in out


@pytest.mark.parametrize(("run", "jobs", "verdict"), [
    (_run(1, conclusion="cancelled"), [], "rerun"),
    # Run 50493738260 of the private repository: "The job was not started because recent
    # account payments have failed", conclusion failure and no step.
    (_run(1, conclusion="failure"), [_job(30, "invariants", "failure", started=False)], "rerun"),
    (_run(1, conclusion="failure"), [_job(30, "invariants", "failure", started=False),
                                     _job(31, "full / test", "failure", "Run unit tests")], "fail"),
    (_run(1, conclusion=None, status="in_progress"), [], "pending"),
    (_run(1, conclusion=None, status="queued"), [], "pending"),
], ids=["cancelled", "no-job-started", "one-job-started", "in-progress", "queued"])
def test_runs_that_are_not_red_are_rerun_or_pending(tmp_path, capsys, run, jobs, verdict):
    code, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh([run], {1: jobs}))
    assert (code, verdicts[CI]["verdict"]) == (1, verdict)


@pytest.mark.parametrize(("runs", "verdict", "run_id"), [
    ([_run(1, conclusion="failure", created="2026-12-19T09:00:00Z"), _run(2)], "pass", 2),
    ([_run(1), _run(2, conclusion="failure", created="2026-12-19T11:00:00Z")], "pass", 1),
    ([_run(1, conclusion="failure"), _run(2, conclusion=None, status="in_progress",
                                          created="2026-12-19T11:00:00Z")], "pending", 2),
], ids=["red-then-green", "green-then-red", "red-then-running"])
def test_a_green_row_of_the_query_passes_otherwise_the_newest_row_decides(tmp_path, capsys, runs, verdict, run_id):
    _, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh(runs, {1: [_job(30, "full / test")],
                                                               2: [_job(31, "full / test")]}))
    assert (verdicts[CI]["verdict"], verdicts[CI]["run_id"]) == (verdict, run_id)


def test_waiting_ends_with_the_run_not_with_the_first_answer(tmp_path, capsys, monkeypatch):
    """v1.19.0's matrix: read right after the push, no run was there yet, and that was taken for the verdict."""
    done = _run(1)
    gh, clock = FakeGh([]), [0.0]
    later = iter([lambda: gh.errors.update({CI: "HTTP 502"}),
                  lambda: (gh.errors.clear(), gh.runs.append({**done, "status": "in_progress", "conclusion": ""})),
                  lambda: gh.runs.__setitem__(0, done)])
    gh.jobs = {1: [_job(11, "lint")]}

    def sleep(seconds):
        clock[0] += seconds
        next(later)()

    monkeypatch.setattr(release_ci, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    code, verdicts, _ = _verdicts(tmp_path, capsys, gh, wait="120")
    assert (code, verdicts[CI]["verdict"], clock[0]) == (0, "pass", 3 * release_ci.POLL_S)


def test_waiting_has_an_end(tmp_path, capsys, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(release_ci, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    code, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh([]), wait="5")
    assert (code, verdicts[CI]["verdict"], clock[0]) == (1, "not_triggered", 300)


def test_a_failed_query_is_unverified_neither_red_nor_green(tmp_path, capsys):
    gh = FakeGh([_run(1)], {1: [_job(30, "full / test")]}, errors={"Lint": "HTTP 403: API rate limit exceeded"})
    code, verdicts, out = _verdicts(tmp_path, capsys, gh, CI, "Lint")
    assert (code, verdicts[CI]["verdict"], verdicts["Lint"]["verdict"]) == (3, "pass", "unverified")
    assert "rate limit" in verdicts["Lint"]["note"] and "Lint: unverified" in out

    gh = FakeGh([_run(1, conclusion="failure")], {1: [_job(30, "full / test", "failure", "x")]},
                errors={"Lint": "HTTP 403: API rate limit exceeded"})
    assert _verdicts(tmp_path, capsys, gh, CI, "Lint")[0] == 1


def test_a_job_list_that_cannot_be_read_leaves_the_run_unverified(tmp_path, capsys):
    code, verdicts, _ = _verdicts(tmp_path, capsys, FakeGh([_run(1, conclusion="failure")]))
    assert (code, verdicts[CI]["verdict"], verdicts[CI]["run_id"]) == (3, "unverified", 1)
    assert verdicts[CI]["note"] == "HTTP 404: Not Found"


def test_without_gh_the_command_says_unverified(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), "--repo", REPO, "--sha", SHA, "--workflow", CI,
                             "--gh", str(tmp_path / "no-gh")], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 3, result.stdout + result.stderr
    assert f"{CI}: unverified" in result.stdout


def test_a_missing_argument_is_exit_2(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), "--repo", REPO, "--workflow", CI],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 2 and "--sha" in result.stderr


KNOWN_LOGS = {
    # The load-sensitive job's own form: pytest -v under xdist, the summary framed by "=".
    "verbose": _log(*_verbose_failure(LISTED, TIMEOUT), *VERBOSE_END,
                    "=" * 19 + " 1 failed, 1 passed, 1 warning in 27.51s " + "=" * 20,
                    "##[error]Process completed with exit code 1."),
    # Public run 47360434885's form: -q, the failure in the short summary, the last line unframed.
    "quiet": _log("." * 72 + " [100%]", "=" * 35 + " FAILURES " + "=" * 35,
                  f"{'_' * 14} {LISTED.split('::')[1]} {'_' * 14}", f"E   AssertionError: {TIMEOUT}",
                  "=" * 27 + " short test summary info " + "=" * 28, f"FAILED {LISTED} - AssertionError: {TIMEOUT}",
                  "1 failed, 12893 passed, 22 skipped, 108 warnings in 1370.12s (0:22:50)"),
}


@pytest.mark.parametrize("log", KNOWN_LOGS.values(), ids=KNOWN_LOGS.keys())
def test_a_listed_test_failing_by_the_known_timeout_is_recorded_only(tmp_path, capsys, log):
    code, verdicts, out = _verdicts(tmp_path, capsys, _green_run_with_load_job(log))
    assert (code, verdicts[CI]["verdict"]) == (0, "pass"), out
    [entry] = verdicts[CI][release_ci.LOAD_KEY]
    assert (entry["verdict"], entry["failed_tests"]) == (release_ci.KNOWN, [LISTED])
    assert entry["steps"] == ["Run the load-sensitive tests"] and entry["url"].endswith("/job/31")


def test_a_skipped_load_job_is_neither_read_nor_counted(tmp_path, capsys):
    gh = FakeGh([_run(1)], {1: [_job(30, "full / test"), _job(31, LOAD_JOB, "skipped", started=False)]})
    code, verdicts, _ = _verdicts(tmp_path, capsys, gh)
    assert (code, [entry["verdict"] for entry in verdicts[CI][release_ci.LOAD_KEY]]) == (0, ["skipped"])


UNLISTED = "tests/unit/test_other.py::test_something"
OTHER_LOGS = {
    "listed-other-assertion": _log(*_verbose_failure(LISTED, "assert 2 == 1"), *VERBOSE_END,
                                   "=" * 19 + " 1 failed, 1 passed in 27.51s " + "=" * 19),
    "unlisted-timeout": _log(*_verbose_failure(UNLISTED, TIMEOUT), *VERBOSE_END,
                             "=" * 19 + " 1 failed, 1 passed in 27.51s " + "=" * 19),
    # The known timeout in one failure does not cover another listed test's different failure.
    "second-listed-other": _log(*_verbose_failure(LISTED, TIMEOUT), f"[gw0] [100%] FAILED {OTHER_LISTED} ",
                                f"{'_' * 10} {OTHER_LISTED.split('::')[1]} {'_' * 10}", "E   assert 500 == 422",
                                *VERBOSE_END, "=" * 19 + " 2 failed, 1 passed in 27.51s " + "=" * 19),
    "install-failed": _log("ERROR: Could not find a version that satisfies the requirement fastmcp",
                           "##[error]Process completed with exit code 1."),
    "collection-error": _log("=" * 35 + " ERRORS " + "=" * 35,
                             f"{'_' * 10} ERROR collecting tests/unit/api/x.py {'_' * 10}",
                             "E   ModuleNotFoundError: No module named 'fastmcp'",
                             "=" * 19 + " 6 deselected, 1 error in 3.10s " + "=" * 19),
    "uncounted-failure": _log(*_verbose_failure(LISTED, TIMEOUT), *VERBOSE_END,
                              "=" * 19 + " 2 failed, 1 passed in 27.51s " + "=" * 19),
}


@pytest.mark.parametrize("log", OTHER_LOGS.values(), ids=OTHER_LOGS.keys())
def test_any_other_failure_of_a_load_job_is_handled_as_a_failure(tmp_path, capsys, log):
    code, verdicts, out = _verdicts(tmp_path, capsys, _green_run_with_load_job(log))
    assert (code, verdicts[CI]["verdict"]) == (1, "pass"), out
    [entry] = verdicts[CI][release_ci.LOAD_KEY]
    assert entry["verdict"] == release_ci.OTHER and entry["reason"], entry
    assert f"{LOAD_JOB}: {release_ci.OTHER}" in out


def test_the_list_is_read_from_its_one_place():
    spec = importlib.util.spec_from_file_location("ci_workflows_for_release_ci", release_ci.LIST_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert release_ci.listed_tests(release_ci.LIST_SOURCE) == module.LOAD_SENSITIVE


def test_a_list_it_cannot_read_stops_the_command(tmp_path, monkeypatch, capsys):
    source = tmp_path / "test_ci_workflows.py"
    source.write_text("LOAD_SENSITIVE = {name for name in NAMES}\n", encoding="utf-8")
    monkeypatch.setattr(release_ci, "LIST_SOURCE", source)
    assert release_ci.main(["release_ci.py", "--repo", REPO, "--sha", SHA, "--workflow", CI], gh=FakeGh([])) == 2
    assert "cannot read the load-sensitive list" in capsys.readouterr().err


def test_the_job_names_it_keys_on_are_those_of_the_workflows():
    workflows = ROOT / ".github" / "workflows"
    full = yaml.safe_load((workflows / "ci-full.yml").read_text(encoding="utf-8"))["jobs"]
    assert full[release_ci.DESKTOP_CALLER]["uses"] == "./.github/workflows/desktop.yml"
    assert [job_id for job_id, job in full.items()
            if release_ci.LOAD_SENSITIVE_JOB in job.get("name", "")] == ["load-sensitive"]
    ci = yaml.safe_load((workflows / "ci.yml").read_text(encoding="utf-8"))
    assert ci["name"] == CI and ci["jobs"]["full"]["uses"] == "./.github/workflows/ci-full.yml"
