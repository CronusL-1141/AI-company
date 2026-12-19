"""Closing reconciliation of a release: read-only lists for the release report (release step "收尾对账").

Maintainer's governance ruling of 12-08, item 21. Reads git, the remotes and the task
wall (the OS database, opened read-only); writes nothing. Every listed line is handled on
the spot or handed to the user; writes go through the authorization registry.

1. Commits of <previous tag>..<frozen sha> (merges left out), each with the tasks its
   8-hex tokens name and their status; commits that name none (scripts/commit_task_ids.py,
   release: and chore: exempt); tokens that name no task (often a commit id).
2. Authorizations and exceptions of the registry (task REGISTRY_TASK) in force with an
   expiry or revocation condition that can come due (not standing or permanent), to check
   against today; decisions since the previous tag, outside the registry, that speak of a
   ruling ("裁定") on a task already closed, name no other task to follow it up and do not say
   it is not to be built ("不施工"). An open task carries its own rulings.
3. Tasks closed since the previous tag whose result and summary memos give none of the four
   closing reasons (fixed, duplicate, risk accepted, direction cancelled), or that say fixed
   without a commit id.
4. Temporary ci/* branches still on the remotes (listing only; deleting them goes through the
   registry). A remote that cannot be read is said so, never shown as empty.
By hand: overdue deadlines (tasks have no deadline field) and quarantined tests whose return
condition is met (their tallies are memos of the root-cause tasks).

Usage (in the repository): python3 scripts/release_reconcile.py <previous tag> <frozen sha>
    [--project <id>] [--no-remote]
The project defaults to the one registered at this repository's main checkout; the database
is the OS one, or AITEAM_DB_PATH. Exit status: 0 the lists were made; 2 git or the database
could not be read.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_TASK = "cd7928c5"
REMOTES = ("origin", "public")
CLOSING_REASONS = ("已修", "重复", "接受风险", "方向取消")
COMMIT_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")
EXPIRY = re.compile(r"^- 到期或撤销条件：(.*)$", re.M)
OPEN = ("pending", "running", "blocked")
STANDING = ("无期限", "常设", "永久")  # an expiry condition that never comes due by date or event

_spec = importlib.util.spec_from_file_location("commit_task_ids", ROOT / "scripts" / "commit_task_ids.py")
commit_task_ids = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commit_task_ids)


class ReadError(Exception):
    pass


def git(*args: str) -> str:
    try:
        return commit_task_ids.git(Path.cwd(), *args)
    except commit_task_ids.GitError as exc:
        raise ReadError(str(exc)) from exc


def database() -> sqlite3.Connection:
    sys.path.insert(0, str(ROOT / "src"))
    from aiteam.storage.connection import default_db_path

    path = default_db_path()
    if not path.is_file():
        raise ReadError(f"no database at {path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def project_id(db: sqlite3.Connection) -> str:
    main_checkout = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()).parent
    row = db.execute("SELECT id FROM projects WHERE root_path = ?", (str(main_checkout),)).fetchone()
    if row is None:
        raise ReadError(f"no project registered at {main_checkout}; give --project")
    return row["id"]


def since(tag: str) -> str:
    """The previous tag's commit time in UTC, in the database's text form."""
    moment = datetime.fromisoformat(git("log", "-1", "--format=%cI", f"{tag}^{{commit}}").strip())
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _token(db: sqlite3.Connection, token: str) -> str:
    """What an 8-hex token of a commit message names: a task, a memo (a registry entry), a commit."""
    task = db.execute("SELECT status FROM tasks WHERE id LIKE ?", (f"{token}%",)).fetchone()
    if task:
        return f"task, {task['status']}" + (" (still open)" if task["status"] in OPEN else "")
    memo = db.execute("SELECT task_id FROM task_memos WHERE id LIKE ?", (f"{token}%",)).fetchone()
    if memo:
        return f"memo of task {memo['task_id'][:8]}"
    try:
        git("cat-file", "-e", f"{token}^{{commit}}")
        return "commit"
    except ReadError:
        return "names nothing known"


def section_commits(db: sqlite3.Connection, revisions: str) -> list[str]:
    lines = ["1. commits and the tasks they name"]
    found = commit_task_ids.commits(Path.cwd(), [revisions])
    for commit in found:
        lines.append(f"   {commit.sha[:8]} {commit.subject[:80]}")
        lines += [f"      {token} {_token(db, token)}" for token in commit_task_ids.task_ids(commit.message)]
    missing = commit_task_ids.without_task(found)
    lines.append("   naming no task:" + ("" if missing else " none"))
    lines += [f"      {commit.sha[:8]} {commit.subject[:80]}" for commit in missing]
    return lines


def section_rulings(db: sqlite3.Connection, project: str, start: str) -> list[str]:
    lines = ["2. authorizations and exceptions with an expiry, rulings without a follow-up"]
    entries = db.execute(
        "SELECT content FROM task_memos WHERE task_id LIKE ? AND memo_type = 'decision' AND invalid_at IS NULL "
        "ORDER BY created_at", (f"{REGISTRY_TASK}%",)).fetchall()
    expiring = []
    for entry in entries:
        content = entry["content"]
        expiry = EXPIRY.search(content)
        if "状态：生效" in content and expiry and not expiry.group(1).startswith(STANDING):
            expiring.append(f"      {content.splitlines()[0][:70]} | {expiry.group(1)[:80]}")
    lines.append("   registry entries in force with an expiry (check against today):" + ("" if expiring else " none"))
    lines += expiring
    rulings = db.execute(
        "SELECT m.task_id, m.content, m.created_at FROM task_memos m JOIN tasks t ON t.id = m.task_id "
        "WHERE m.project_id = ? AND m.memo_type = 'decision' AND m.invalid_at IS NULL AND m.created_at >= ? "
        "AND m.content LIKE '%裁定%' AND m.task_id NOT LIKE ? AND t.status NOT IN (?, ?, ?) ORDER BY m.created_at",
        (project, start, f"{REGISTRY_TASK}%", *OPEN)).fetchall()
    bare = [ruling for ruling in rulings if "不施工" not in ruling["content"]
            and not any(not ruling["task_id"].startswith(token)
                        for token in commit_task_ids.task_ids(ruling["content"]))]
    lines.append("   rulings since the previous tag on a closed task, naming no follow-up task and no 不施工:"
                 + ("" if bare else " none"))
    lines += [f"      task {r['task_id'][:8]} {r['created_at'][:16]} {r['content'].splitlines()[0][:70]}" for r in bare]
    return lines


def section_closed(db: sqlite3.Connection, project: str, start: str) -> list[str]:
    lines = ["3. tasks closed since the previous tag without a closing reason or evidence"]
    closed = db.execute("SELECT id, title, result FROM tasks WHERE project_id = ? AND status = 'completed' "
                        "AND completed_at >= ? ORDER BY completed_at", (project, start)).fetchall()
    flagged = []
    for task in closed:
        summaries = db.execute("SELECT content FROM task_memos WHERE task_id = ? AND memo_type = 'summary' "
                               "AND invalid_at IS NULL", (task["id"],)).fetchall()
        text = "\n".join([task["result"] or ""] + [memo["content"] for memo in summaries])
        reasons = [reason for reason in CLOSING_REASONS if reason in text]
        if not reasons:
            flagged.append(f"      {task['id'][:8]} {task['title'][:70]} (no closing reason)")
        elif reasons == ["已修"] and not COMMIT_ID.search(text.replace(task["id"][:8], "")):
            flagged.append(f"      {task['id'][:8]} {task['title'][:70]} (fixed, but no commit id)")
    lines.append("   none" if not flagged else f"   {len(closed)} closed, these need a reason or evidence:")
    return lines + flagged


def section_branches(remote_check: bool) -> list[str]:
    lines = ["4. temporary ci/* branches still on the remotes (list only)"]
    if not remote_check:
        return lines + ["   not checked (--no-remote)"]
    known = set(git("remote").split())
    for remote in REMOTES:
        if remote not in known:
            lines.append(f"   {remote}: no such remote here")
            continue
        try:
            heads = git("ls-remote", "--heads", remote, "ci/*").split()
        except ReadError as exc:
            lines.append(f"   {remote}: could not read ({exc}); not the same as none")
            continue
        branches = [ref.removeprefix("refs/heads/") for ref in heads if ref.startswith("refs/heads/")]
        lines.append(f"   {remote}: " + (", ".join(branches) if branches else "none"))
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("previous_tag")
    parser.add_argument("frozen_sha")
    parser.add_argument("--project", help="project id (default: the one at this repository's main checkout)")
    parser.add_argument("--no-remote", action="store_true", help="skip reading the remotes' ci/* branches")
    args = parser.parse_args(argv[1:])
    try:
        db = database()
        project = args.project or project_id(db)
        start = since(args.previous_tag)
        lines = [f"reconciliation {args.previous_tag}..{args.frozen_sha}, project {project[:8]}, since {start} UTC"]
        lines += section_commits(db, f"{args.previous_tag}..{args.frozen_sha}")
        lines += section_rulings(db, project, start)
        lines += section_closed(db, project, start)
        lines += section_branches(not args.no_remote)
    except (ReadError, sqlite3.Error) as exc:
        print(f"cannot reconcile: {exc}", file=sys.stderr)
        return 2
    lines.append("by hand: overdue deadlines; "
                 "quarantined tests whose return condition is met (release step '负载敏感作业')")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
