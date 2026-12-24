"""A release commit's CI verdicts, one per workflow, read-only (release step "公开仓 CI").

Each workflow is queried on its own, filtered by commit, branch, event and workflow name:
unfiltered, the scheduled runs on the same commit push the CI row out of the default list.
Verdicts:
  pass           a run of the query is completed with success
  fail           the latest run ended red (failure, timed_out and the like)
  not_triggered  no run at all: not triggered (yet), never a pass
  pending        the latest run is not finished
  rerun          cancelled, or every failed job never started (no step ran: no hosted
                 runner, billing): not red, the user reruns it
  unverified     a query failed (network, rate limit, no gh): neither red nor green
Failed jobs come with their failed steps and job links; a job of the desktop workflow
(desktop.yml, called by ci-full.yml's DESKTOP_CALLER job) is marked desktop. Whether a
failure is desktop-only is the reader's call, made on the logs.
The load-sensitive jobs (LOAD_SENSITIVE_JOB in the name) do not fail the run; each failed
one is read from its log: load_sensitive_known when every failed test is on the list
(LOAD_SENSITIVE of tests/unit/test_ci_workflows.py, its one place) and fails with
KNOWN_FAILURE, recorded only; anything else is load_sensitive_other, handled as a failure.

Usage: python3 scripts/release_ci.py --repo OWNER/NAME --sha SHA [--branch master]
    [--event push] --workflow "AI Team OS CI" [--workflow Lint ...] [--wait MINUTES]
    [--json OUT] [--gh PATH]
--wait reads again every minute until each workflow has a verdict: a run shows up a while
after the push, and one failed query in an hour of them decides nothing.
Exit status: 0 every workflow passes (a known load-sensitive failure included); 1 any
fail, not_triggered, pending, rerun or load_sensitive_other; 3 none of these but a
workflow unverified; 2 bad arguments or the load-sensitive list cannot be read.
"""

from __future__ import annotations

import argparse
import ast
import codecs
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIST_SOURCE = ROOT / "tests" / "unit" / "test_ci_workflows.py"
LIST_NAME = "LOAD_SENSITIVE"
LOAD_SENSITIVE_JOB = "load-sensitive"
DESKTOP_CALLER = "desktop"
KNOWN_FAILURE = "timeout_after_send"
KNOWN, OTHER = "load_sensitive_known", "load_sensitive_other"
LOAD_KEY = "load_sensitive"  # a workflow's load-sensitive jobs in the JSON
RUN_FIELDS = "databaseId,status,conclusion,url,createdAt"
GREEN = ("success", "skipped", "neutral")
RED_STEP = ("failure", "timed_out", "cancelled")
BLOCKING = ("fail", "not_triggered", "pending", "rerun")
UNSETTLED = ("not_triggered", "pending", "unverified")  # what --wait waits out
POLL_S = 60

# pytest -v under xdist: "[gw0] [ 14%] FAILED tests/x.py::test_y[p]"
FAILED_LINE = re.compile(r"^(?:\[gw\d+\] \[\s*\d+%\] )?FAILED (\S+::\S+)")
# The last line, framed by "=" or (under -q) not: "1 failed, 6 passed, 1 warning in 27.51s"
SUMMARY_LINE = re.compile(r"^=*\s*(\d+ \w+(?:, \d+ \w+)*) in [\d.]+s\b")
SECTION_LINE = re.compile(r"^=+ (.+?) =+$")
BLOCK_HEADER = re.compile(r"^_{3,} (.+?) _{3,}$")
LOG_TIME = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
BOM = codecs.BOM_UTF8.decode("utf-8")  # gh starts a step's log with one

Gh = Callable[[list[str]], str]


class GhError(Exception):
    pass


class ListError(Exception):
    pass


@dataclass(frozen=True)
class Query:
    repo: str
    sha: str
    branch: str
    event: str


@dataclass
class Verdict:
    workflow: str
    verdict: str
    run_id: int | None = None
    url: str | None = None
    failed_jobs: list[dict] = field(default_factory=list)
    load_jobs: list[dict] = field(default_factory=list)
    note: str = ""


def gh_cli(executable: str) -> Gh:
    def call(args: list[str]) -> str:
        try:
            done = subprocess.run([executable, *args], capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GhError(f"gh did not run: {exc}") from exc
        if done.returncode != 0:
            raise GhError(done.stderr.strip() or f"gh exited {done.returncode}")
        return done.stdout
    return call


def _json(gh: Gh, args: list[str]):
    output = gh(args)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise GhError(f"gh {' '.join(args[:2])} gave no JSON: {output[:200]!r}") from exc


def _string(node: ast.expr, constants: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    if isinstance(node, ast.FormattedValue) and node.conversion == -1 and node.format_spec is None:
        return _string(node.value, constants)
    if isinstance(node, ast.JoinedStr):
        return "".join(_string(part, constants) for part in node.values)
    raise ListError(f"line {node.lineno}: {ast.unparse(node)} is not a string read without running the file")


def listed_tests(source: Path) -> frozenset[str]:
    """LOAD_SENSITIVE as written in its file, its strings resolved against the file's
    module-level string constants, without importing the test module."""
    try:
        tree = ast.parse(source.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise ListError(f"cannot read {source}: {exc}") from exc
    constants: dict[str, str] = {}
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
            continue
        name = node.targets[0].id
        if name == LIST_NAME:
            if not isinstance(node.value, ast.Set):
                raise ListError(f"{source}: {LIST_NAME} is not a set literal")
            return frozenset(_string(element, constants) for element in node.value.elts)
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            constants[name] = node.value.value
    raise ListError(f"{source}: no {LIST_NAME}")


def _log_lines(raw: str) -> list[str]:
    """`gh run view --job ID --log` lines are "job<TAB>step<TAB>timestamp text"."""
    return [LOG_TIME.sub("", line.split("\t")[-1].removeprefix(BOM)) for line in raw.splitlines()]


def _failure_blocks(lines: list[str]) -> dict[str, str]:
    """The FAILURES and ERRORS sections of a pytest log, by block header."""
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        section = SECTION_LINE.match(line)
        if section:
            current = [] if section.group(1) in ("FAILURES", "ERRORS") else None
            continue
        header = BLOCK_HEADER.match(line)
        if header and current is not None:
            current = blocks.setdefault(header.group(1), [])
        elif current is not None:
            current.append(line)
    return {header: "\n".join(text) for header, text in blocks.items()}


def classify_log(raw: str, listed: frozenset[str]) -> tuple[str, list[str], str]:
    """(load_sensitive_known or load_sensitive_other, failed tests, why) from a failed
    load-sensitive job's log."""
    lines = _log_lines(raw)
    failed = sorted({match.group(1) for line in lines if (match := FAILED_LINE.match(line))})
    summary = next((match.group(1) for line in reversed(lines) if (match := SUMMARY_LINE.match(line))), None)
    if summary is None:
        return OTHER, failed, "no pytest summary in the log (install or collection failed?)"
    counted = re.search(r"(\d+) failed", summary)
    if re.search(r"\d+ errors?\b", summary):
        return OTHER, failed, f"pytest reports errors: {summary}"
    if not failed or counted is None or int(counted.group(1)) != len(failed):
        return OTHER, failed, f"the failed tests in the log do not add up to: {summary}"
    unlisted = [test for test in failed if test not in listed]
    if unlisted:
        return OTHER, failed, "not on the list: " + ", ".join(unlisted)
    blocks = _failure_blocks(lines)
    other = [test for test in failed if KNOWN_FAILURE not in blocks.get(".".join(test.split("::")[1:]), "")]
    if other:
        return OTHER, failed, f"no {KNOWN_FAILURE} in the failure of: " + ", ".join(other)
    return KNOWN, failed, f"every failure is {KNOWN_FAILURE}"


def _is_load_sensitive(job: dict) -> bool:
    return LOAD_SENSITIVE_JOB in job["name"]


def _failed_steps(job: dict) -> list[str]:
    return [step["name"] for step in job.get("steps") or [] if step.get("conclusion") in RED_STEP]


def _load_job(gh: Gh, query: Query, job: dict, listed: frozenset[str]) -> dict:
    entry = {"name": job["name"], "verdict": "", "failed_tests": [], "reason": "",
             "steps": _failed_steps(job), "url": job.get("url")}
    if job.get("status") != "completed":
        entry["verdict"] = "pending"
    elif job.get("conclusion") in GREEN:
        entry["verdict"] = "pass" if job["conclusion"] == "success" else job["conclusion"]
    else:
        log = gh(["run", "view", "-R", query.repo, "--job", str(job["databaseId"]), "--log"])
        entry["verdict"], entry["failed_tests"], entry["reason"] = classify_log(log, listed)
    return entry


def _failed_job(job: dict) -> dict:
    return {"name": job["name"], "steps": _failed_steps(job),
            "desktop": DESKTOP_CALLER in job["name"].split(" / ")[:-1], "url": job.get("url")}


def _judge_run(gh: Gh, query: Query, workflow: str, run: dict, listed: frozenset[str]) -> Verdict:
    verdict = Verdict(workflow, "", run_id=run["databaseId"], url=run.get("url"))
    if run["status"] != "completed":
        verdict.verdict = "pending"
        return verdict
    if run["conclusion"] == "cancelled":
        verdict.verdict, verdict.note = "rerun", "cancelled"
        return verdict
    jobs = _json(gh, ["run", "view", str(run["databaseId"]), "-R", query.repo, "--json", "jobs"])["jobs"]
    failed = [job for job in jobs if not _is_load_sensitive(job) and job.get("conclusion") not in GREEN]
    verdict.failed_jobs = [_failed_job(job) for job in failed]
    verdict.load_jobs = [_load_job(gh, query, job, listed) for job in jobs if _is_load_sensitive(job)]
    if run["conclusion"] == "success":
        verdict.verdict = "pass"
    elif failed and not any(job.get("steps") for job in failed):
        verdict.verdict = "rerun"
        verdict.note = "no failed job ran a step (no hosted runner, or billing): see the run's annotations"
    else:
        verdict.verdict = "fail"
        if not failed:
            verdict.note = f"the run is {run['conclusion']} without a failed job: see the run page"
    return verdict


def judge(gh: Gh, query: Query, workflow: str, listed: frozenset[str]) -> Verdict:
    run: dict | None = None
    try:
        runs = _json(gh, ["run", "list", "-R", query.repo, "-b", query.branch, "-c", query.sha,
                          "-e", query.event, "-w", workflow, "--json", RUN_FIELDS])
        if not runs:
            return Verdict(workflow, "not_triggered", note="no run: not triggered (yet), not a pass")
        newest_first = sorted(runs, key=lambda row: row["createdAt"], reverse=True)
        run = next((row for row in newest_first if row["status"] == "completed" and row["conclusion"] == "success"),
                   newest_first[0])
        return _judge_run(gh, query, workflow, run, listed)
    except GhError as exc:
        found = run or {}
        return Verdict(workflow, "unverified", run_id=found.get("databaseId"), url=found.get("url"), note=str(exc))


def as_json(v: Verdict) -> dict:
    """The JSON form other release scripts read; its keys are an interface."""
    return {"workflow": v.workflow, "verdict": v.verdict, "run_id": v.run_id, "url": v.url,
            "failed_jobs": v.failed_jobs, LOAD_KEY: v.load_jobs, "note": v.note}


def exit_status(verdicts: list[Verdict]) -> int:
    if any(v.verdict in BLOCKING or any(entry["verdict"] == OTHER for entry in v.load_jobs)
           for v in verdicts):
        return 1
    return 3 if any(v.verdict == "unverified" for v in verdicts) else 0


def render(query: Query, verdicts: list[Verdict]) -> str:
    lines = [f"CI of {query.sha} on {query.repo} {query.branch} ({query.event})"]
    for v in verdicts:
        lines.append(f"{v.workflow}: {v.verdict}" + (f"  run {v.run_id} {v.url}" if v.run_id else "")
                     + (f"  ({v.note})" if v.note else ""))
        for job in v.failed_jobs:
            lines.append(f"  failed job{' [desktop]' if job['desktop'] else ''}: {job['name']}; "
                         f"steps: {', '.join(job['steps']) or 'none ran'}; {job['url']}")
        for entry in v.load_jobs:
            lines.append(f"  {entry['name']}: {entry['verdict']}" + (f"; {entry['reason']}" if entry["reason"] else "")
                         + (f"; {entry['url']}" if entry["verdict"] != "pass" else ""))
            lines += [f"    {test}" for test in entry["failed_tests"]]
    return "\n".join(lines)


def main(argv: list[str], gh: Gh | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument("--sha", required=True, help="the full commit id")
    parser.add_argument("--branch", default="master", help="the branch the runs are on (default master)")
    parser.add_argument("--event", default="push", help="the event that started them (default push)")
    parser.add_argument("--workflow", action="append", required=True, help="a workflow name; repeat for more")
    parser.add_argument("--wait", type=float, default=0, metavar="MINUTES", help="how long to wait for the verdicts")
    parser.add_argument("--json", type=Path, help="also write the verdicts to this file")
    parser.add_argument("--gh", default="gh", help="the gh executable")
    args = parser.parse_args(argv[1:])
    try:
        listed = listed_tests(LIST_SOURCE)
    except ListError as exc:
        print(f"cannot read the load-sensitive list: {exc}", file=sys.stderr)
        return 2
    query = Query(args.repo, args.sha, args.branch, args.event)
    deadline = time.monotonic() + args.wait * 60
    while True:
        verdicts = [judge(gh or gh_cli(args.gh), query, workflow, listed) for workflow in args.workflow]
        if time.monotonic() >= deadline or not any(v.verdict in UNSETTLED for v in verdicts):
            break
        time.sleep(POLL_S)
    print(render(query, verdicts))
    if args.json:
        args.json.write_text(json.dumps({"workflows": [as_json(v) for v in verdicts]}, ensure_ascii=False, indent=2)
                             + "\n", encoding="utf-8")
    return exit_status(verdicts)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
