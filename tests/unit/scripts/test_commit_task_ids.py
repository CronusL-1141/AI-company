"""Which commits name no task (scripts/commit_task_ids.py), and I40 only ever warns about them."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import git

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "commit_task_ids.py"
_spec = importlib.util.spec_from_file_location("commit_task_ids_under_test", SCRIPT)
commit_task_ids = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commit_task_ids)



def _commit(repo: Path, message: str) -> str:
    git(repo, "commit", "--allow-empty", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A clone whose origin has one task-less commit; three more are local only."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", str(work))
    _commit(work, "feat: pushed before, no task")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "master")
    git(work, "fetch", "-q", "origin")
    return work


@pytest.mark.parametrize(("message", "expected"), [
    ("fix: 改了守卫（任务 6d8b95cf）", ["6d8b95cf"]),
    ("feat: x\n\n任务 6d8b95cf-39a6-48cd-be46-956e6e9d155c", ["6d8b95cf"]),
    ("fix: a1b2c3d 是七位，a1b2c3d4e 是九位", []),
    ("fix: 大写 6D8B95CF 不算", []),
    ("docs: 两个 aaaaaaaa 与 bbbbbbbb，重复的 aaaaaaaa", ["aaaaaaaa", "bbbbbbbb"]),
], ids=["inline", "uuid", "seven-and-nine", "upper", "two"])
def test_task_ids_are_eight_lowercase_hex_characters_standing_alone(message, expected):
    assert commit_task_ids.task_ids(message) == expected


@pytest.mark.parametrize(("subject", "expected"), [
    ("release: v1.18.2：说明", True),
    ("chore: 基线推进", True),
    ("chore(rules): 发版清单移位", True),
    ("chore!: 破坏性", True),
    ("fix: 修了", False),
    ("docs: 纯文档", False),
    ("chores: 不是 chore", False),
    ("Merge branch 'cc/x'", False),
])
def test_only_release_and_chore_subjects_are_exempt(subject, expected):
    assert commit_task_ids.exempt(subject) is expected


def test_commits_not_pushed_without_a_task_are_listed(repo: Path):
    _commit(repo, "fix: 有任务号（任务 6d8b95cf）")
    docs = _commit(repo, "docs: 外部贡献者改了一处措辞")
    _commit(repo, "chore: 例行维护")
    git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "feat: 侧枝有任务 aaaaaaaa")
    git(repo, "checkout", "-q", "master")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'side'", "side")
    result = _run(repo)
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == [f"{docs[:8]} docs: 外部贡献者改了一处措辞"]


def test_nothing_listed_when_every_unpushed_commit_names_a_task(repo: Path):
    _commit(repo, "fix: 有任务号 6d8b95cf")
    result = _run(repo)
    assert (result.returncode, result.stdout) == (0, "")


def test_a_range_is_checked_as_given(repo: Path):
    base = git(repo, "rev-parse", "HEAD").strip()
    first = _commit(repo, "fix: 无任务")
    result = _run(repo, f"{base}..HEAD")
    assert (result.returncode, result.stdout) == (1, f"{first[:8]} fix: 无任务\n")
    result = _run(repo, "HEAD")
    assert result.returncode == 1 and len(result.stdout.splitlines()) == 2


def test_without_a_remote_tracking_branch_it_cannot_tell(tmp_path: Path):
    git(tmp_path, "init", "-q", str(tmp_path / "solo"))
    _commit(tmp_path / "solo", "feat: 无任务")
    result = _run(tmp_path / "solo")
    assert result.returncode == 2 and "remote-tracking" in result.stderr


def test_a_bad_range_cannot_tell(repo: Path):
    result = _run(repo, "no-such-ref..HEAD")
    assert result.returncode == 2 and result.stderr


def _i40_block() -> str:
    text = (ROOT / "scripts" / "check_invariants.sh").read_text(encoding="utf-8")
    return re.search(r"^# ── I40:.*?(?=\n\n)", text, re.M | re.S).group(0)


@pytest.mark.parametrize("state", ["missing", "cannot-tell"])
def test_i40_warns_and_never_fails_the_invariants(repo: Path, tmp_path: Path, state: str):
    if state == "missing":
        _commit(repo, "fix: 无任务")
    else:
        git(repo, "remote", "remove", "origin")
    (repo / "scripts").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / "commit_task_ids.py")
    preamble = ('FAIL=0\nwarn() { printf "WARN [%s] %s\\n" "$1" "$2"; }\n'
                'fail() { printf "FAIL [%s] %s\\n" "$1" "$2"; FAIL=1; }\nok() { printf "OK [%s] %s\\n" "$1" "$2"; }\n')
    result = subprocess.run(["bash", "-c", preamble + _i40_block() + '\nexit "$FAIL"'], cwd=repo,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("WARN [I40]"), result.stdout
    if state == "missing":
        assert "fix: 无任务" in result.stdout
