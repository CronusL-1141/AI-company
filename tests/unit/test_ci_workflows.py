"""The CI workflows keep the three promises the release process leans on.

Read from .github/workflows (no GitHub run is involved): the light checks start on
every branch a release is pushed to, a release commit's run on master or main is
never cancelled or displaced by a later trigger, and a serial diagnosis run installs
what the parallel job on the same Python installs.
"""

import re
from pathlib import Path

import pytest
import yaml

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


def _unit_test_jobs() -> dict[str, dict]:
    jobs = {f"{file}:{name}": job for file in ("ci-full.yml", "serial-diagnosis.yml")
            for name, job in _workflow(file)["jobs"].items()}
    return {name: job for name, job in jobs.items()
            if any("pytest tests/unit/" in str(step.get("run", "")) for step in job["steps"])}


def test_every_unit_test_job_installs_through_the_one_script():
    jobs = _unit_test_jobs()
    assert {"ci-full.yml:test", "ci-full.yml:python-matrix", "serial-diagnosis.yml:serial"} <= set(jobs)
    for name, job in jobs.items():
        installs = [step["run"] for step in job["steps"] if "pip install" in str(step.get("run", ""))
                    or "ci_test_env.sh" in str(step.get("run", ""))]
        assert len(installs) == 1 and installs[0].startswith("bash scripts/ci_test_env.sh "), (name, installs)
        assert "env" not in job, (name, "set the environment in scripts/ci_test_env.sh")
