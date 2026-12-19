"""The closing reconciliation lists, read-only, what a release leaves to settle
(scripts/release_reconcile.py, release step "收尾对账"). The database is built from the
production models; the repository is a scratch one with a previous tag."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from testlib import git

from aiteam.storage.models import Base

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_reconcile.py"
PROJECT = "11111111-0000-0000-0000-000000000000"
LATER = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
EARLIER = "2000-01-01 00:00:00.000000"


def _id(prefix: str) -> str:
    return prefix + hashlib.sha256(prefix.encode()).hexdigest()[:28]


def _task(db, prefix: str, status: str, *, result: str = "", completed: str | None = None) -> None:
    db.execute(
        'INSERT INTO tasks (id, title, description, status, result, project_id, depends_on, depth, "order", '
        "priority, horizon, tags, config, created_at, completed_at) "
        "VALUES (?, ?, '', ?, ?, ?, '[]', 0, 0, 'medium', 'mid', '[]', '{}', ?, ?)",
        (_id(prefix), f"task {prefix}", status, result, PROJECT, EARLIER, completed))


def _memo(db, prefix: str, task: str, memo_type: str, content: str, created: str = LATER) -> None:
    db.execute("INSERT INTO task_memos (id, task_id, project_id, author, memo_type, content, scope_path, meta, "
               "created_at) VALUES (?, ?, ?, 'leader', ?, ?, '', '{}', ?)",
               (_id(prefix), _id(task), PROJECT, memo_type, content, created))


@pytest.fixture()
def scene(tmp_path: Path):
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "commit", "-q", "--allow-empty", "-m", "release: v0.1")
    git(repo, "tag", "v0.1")
    tagged_commit = git(repo, "rev-parse", "HEAD").strip()
    for message in ("feat: 有任务（任务 aaaaaaaa）", "fix: 引用登记 dddddddd 与提交 " + tagged_commit[:8],
                    "fix: 无任务", "chore: 例行"):
        git(repo, "commit", "-q", "--allow-empty", "-m", message)
    frozen = git(repo, "rev-parse", "HEAD").strip()

    path = tmp_path / "aiteam.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    main_checkout = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).parent
    db = sqlite3.connect(path)
    db.execute("INSERT INTO projects (id, name, root_path, description, config, created_at, updated_at) "
               "VALUES (?, 'p', ?, '', '{}', ?, ?)", (PROJECT, str(main_checkout), EARLIER, EARLIER))
    _task(db, "aaaaaaaa", "running")
    _task(db, "cd7928c5", "pending")
    _task(db, "bbbbbbb1", "completed", result="已修，提交 0123abcd，测试 12 条通过", completed=LATER)
    _task(db, "bbbbbbb2", "completed", result="做完了", completed=LATER)
    _task(db, "bbbbbbb3", "completed", result="已修", completed=LATER)
    _task(db, "bbbbbbb4", "completed", result="", completed=LATER)
    _memo(db, "bbbbbbb5", "bbbbbbb4", "summary", "重复：同 aaaaaaaa")
    _task(db, "bbbbbbb6", "completed", result="很早以前关的", completed=EARLIER)
    _task(db, "cccccccc", "completed", result="方向取消", completed=LATER)
    _memo(db, "dddddddd", "cd7928c5", "decision", "【授权】限期的\n- 状态：生效\n- 到期或撤销条件：v9.0 发版收尾时失效")
    _memo(db, "dddddddf", "cd7928c5", "decision", "【不下放】常设的\n- 状态：生效\n- 到期或撤销条件：常设；放宽须裁定")
    _memo(db, "ddddddd1", "cd7928c5", "decision", "【授权】已失效\n- 状态：已撤销\n- 到期或撤销条件：v1.0 失效")
    _memo(db, "eeeeeee1", "cccccccc", "decision", "维护者裁定：改成 A")
    _memo(db, "eeeeeee2", "cccccccc", "decision", "维护者裁定：改成 B，跟进任务 aaaaaaaa")
    _memo(db, "eeeeeee3", "cccccccc", "decision", "维护者裁定：方向，不施工")
    _memo(db, "eeeeeee4", "aaaaaaaa", "decision", "维护者裁定：开着的任务自己跟进")
    _memo(db, "eeeeeee5", "cccccccc", "decision", "维护者裁定：上个版本之前的", created=EARLIER)
    db.commit()
    db.close()
    return repo, path, frozen, tagged_commit


def _run(repo: Path, db: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "AITEAM_DB_PATH": str(db)}
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo, env=env, capture_output=True,
                          text=True, encoding="utf-8")


def _section(output: str, number: int) -> str:
    start = output.index(f"\n{number}. ")
    end = output.find(f"\n{number + 1}. ", start + 1)
    return output[start:] if end < 0 else output[start:end]


def test_the_four_lists(scene):
    repo, db, frozen, tagged_commit = scene
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    result = _run(repo, db, "v0.1", frozen, "--no-remote")
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout

    commits = _section(out, 1)
    assert "aaaaaaaa task, running (still open)" in commits
    assert f"dddddddd memo of task {_id('cd7928c5')[:8]}" in commits
    assert f"{tagged_commit[:8]} commit\n" in commits
    naming_none = commits.split("naming no task:", 1)[1]
    assert "fix: 无任务" in naming_none and "chore" not in naming_none and "release" not in naming_none

    rulings = _section(out, 2)
    assert "【授权】限期的 | v9.0 发版收尾时失效" in rulings
    assert "常设的" not in rulings and "已失效" not in rulings
    assert "改成 A" in rulings
    assert all(text not in rulings for text in ("改成 B", "方向，不施工", "开着的任务", "上个版本之前"))

    closed = _section(out, 3)
    assert "bbbbbbb2 task bbbbbbb2 (no closing reason)" in closed
    assert "bbbbbbb3 task bbbbbbb3 (fixed, but no commit id)" in closed
    assert all(prefix not in closed for prefix in ("bbbbbbb1", "bbbbbbb4", "bbbbbbb6", "cccccccc"))

    assert "not checked (--no-remote)" in _section(out, 4)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_a_remote_that_cannot_be_read_is_not_shown_as_empty(scene, tmp_path: Path):
    repo, db, frozen, _ = scene
    git(repo, "remote", "add", "origin", str(tmp_path / "missing.git"))
    out = _run(repo, db, "v0.1", frozen).stdout
    branches = _section(out, 4)
    assert "origin: could not read" in branches and "public: no such remote here" in branches


def test_a_missing_database_or_project_cannot_reconcile(scene, tmp_path: Path):
    repo, db, frozen, _ = scene
    missing = _run(repo, tmp_path / "none.db", "v0.1", frozen, "--no-remote")
    assert missing.returncode == 2 and "no database" in missing.stderr
    other = _run(repo, db, "v0.1", frozen, "--no-remote", "--project", "99999999")
    assert other.returncode == 0 and "1. commits" in other.stdout
    sqlite3.connect(db).execute("DELETE FROM projects").connection.commit()
    unregistered = _run(repo, db, "v0.1", frozen, "--no-remote")
    assert unregistered.returncode == 2 and "give --project" in unregistered.stderr
