"""Tool calls as Claude Code announces them, one or more for every thing the guards say, on real repositories.

What the hook process answered to them before the judging moved into the service is recorded
in tests/fixtures/cc-hooks/guard-answers.json (its header says from which commit).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from aiteam.api import cc_config_scope
from aiteam.hooks import user_notice
from aiteam.storage.repository import StorageRepository

from ._repos import build_detached_worktree, build_worktree_scenario, commit_file, git, git_out, init_repo

SESSIONS = {"A": "aaaaaaaa-1111-4111-8111-111111111111", "B": "bbbbbbbb-2222-4222-8222-222222222222"}


class Stage:
    """A user's home folder, a checkout, and the Claude Code processes their two sessions run in."""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.config = root / "home" / "work-account"  # not the default folder: an account of its own
        self.data = self.home / ".aiteam"
        for folder in (self.config / "sessions", self.data):
            folder.mkdir(parents=True)
        self.main = root / "main"
        self.pids = {"A": os.getpid(), "B": os.getppid()}
        for name in self.pids:
            self.register(name)

    def register(self, name: str) -> None:
        """Claude Code's own registry entry for the process a session runs in."""
        pid = self.pids[name]
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True,
                                 env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}).stdout.strip()
        (self.config / "sessions" / f"{pid}.json").write_text(json.dumps(
            {"pid": pid, "sessionId": SESSIONS[name], "procStart": started, "entrypoint": "cli"}))

    def call(self, tool: str, tool_input: dict, session: str = "A", cwd: Path | None = None, agent: str = "") -> dict:
        payload = {"session_id": SESSIONS[session], "cwd": str(cwd or self.main), "hook_event_name": "PreToolUse",
                   "transcript_path": str(self.config / "projects" / "-main" / f"{SESSIONS[session]}.jsonl"),
                   "permission_mode": "default", "tool_name": tool, "tool_input": tool_input,
                   "tool_use_id": f"toolu_{session}"}
        return payload | ({"agent_id": agent, "agent_type": "builder"} if agent else {})

    def bash(self, command: str, session: str = "A", cwd: Path | None = None, agent: str = "") -> dict:
        return self.call("Bash", {"command": command, "description": "d"}, session, cwd, agent)

    def briefed(self, name: str) -> None:
        """The session got its brief at its start, which leaves the hint about dispatching to the first dispatch."""
        with cc_config_scope.bound(self.config):
            user_notice._write_record("cc", SESSIONS[name], lambda record: user_notice._usable(
                record, time.time())._replace(project="main", memories="m"))

    # What a call left behind, and how to compare two runs of it.

    def left_behind(self) -> dict:
        claims, notices = self.data / "branch-claims.json", self.data / "notice-local.cc.jsonl"
        return self.settled({
            "claims": json.loads(claims.read_text(encoding="utf-8"))["claims"] if claims.exists() else {},
            "notices": [json.loads(line) for line in notices.read_text(encoding="utf-8").splitlines()]
            if notices.exists() else [],
        })

    def settled(self, value: object, key: str = "") -> object:
        """`value` without what differs between two runs of the same thing: this folder, ids, clocks, processes."""
        if isinstance(value, dict):
            return {self.settled(name): self.settled(item, name) for name, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.settled(item) for item in value]
        if key in ("ts", "at", "pid", "start"):
            return f"<{key}>"
        if not isinstance(value, str):
            return value
        for folder in (os.path.realpath(self.root), str(self.root)):
            value = value.replace(folder, "<root>")
        for what, pattern in (("pid", r"(?<=pid )\d+"),  # first: a seven-digit one would pass for a commit
                              ("hex", r"\b(?=[0-9a-f]*[0-9])[0-9a-f]{7,64}\b"),
                              ("time", r"\d\d-\d\d \d\d:\d\d")):
            value = re.sub(pattern, f"<{what}>", value, flags=re.ASCII)
        return value


Case = Callable[[Stage], list[dict]]
CASES: dict[str, Case] = {}


def case(function: Case) -> Case:
    CASES[function.__name__] = function
    return function


def _commands(*commands: str) -> Case:
    def calls(stage: Stage) -> list[dict]:
        init_repo(stage.main)
        return [stage.bash(command) for command in commands]

    return calls


CASES["reminders_about_a_command"] = _commands(
    "rm -rf *", "psql -c 'DROP TABLE users'", "git push origin main --force", "chmod 777 deploy.sh",
    "ls -la && git status", "git commit -m \"$(cat <<'EOF'\ndocs: DROP TABLE orders was reverted\nEOF\n)\"")
CASES["secret_files"] = _commands(
    "git add .env", "git add src/app.py config/server.pem", "git add credentials.json", "git add $FILES",
    "git add .env.example src/app.py", "echo 'git add .env'")


@case
def written_files(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    secret = "api_" + 'key = "abc"'
    return [
        stage.call("Write", {"file_path": str(stage.main / "a.py"), "content": secret}),
        stage.call("Edit", {"file_path": str(stage.main / "a.py"), "old_string": "x", "new_string": secret}),
        stage.call("Edit", {"file_path": str(stage.main / ".env"), "old_string": "x", "new_string": "y"}),
        stage.call("Write", {"file_path": str(stage.data / "reports" / "r.md"), "content": "# r"}),
        stage.call("Write", {"file_path": str(stage.main / "docs" / "r.md"), "content": "# r"}),
    ]


@case
def removing_a_worktree_with_uncommitted_work(stage: Stage) -> list[dict]:
    worktree = build_worktree_scenario(stage.root, "dirty")
    return [stage.bash(command) for command in (
        f'git worktree remove "{worktree}"', f'git worktree remove --force "{worktree}"', f'rm -rf "{worktree}"',
        f'cd "{worktree}" && git status', f'grep -rn "git worktree remove {worktree}" docs')]


@case
def removing_a_clean_worktree(stage: Stage) -> list[dict]:
    worktree = build_worktree_scenario(stage.root, "local_unlanded")
    return [stage.bash(f'git worktree remove "{worktree}"'), stage.bash(f'rm -rf "{worktree}"')]


@case
def removing_a_detached_worktree(stage: Stage) -> list[dict]:
    worktree, _head = build_detached_worktree(stage.root, "orphan")
    return [stage.bash(f'git worktree remove "{worktree}"')]


@case
def deleting_branches(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    git(["branch", "merged"], stage.main)
    git(["checkout", "-q", "-b", "unmerged"], stage.main)
    commit_file(stage.main, "only-here.txt", "x\n", "sole copy")
    git(["checkout", "-q", "master"], stage.main)
    return [stage.bash("git branch -D merged"), stage.bash("git branch -D unmerged"),
            stage.bash("git branch -D merged unmerged", agent="a1")]


@case
def teardowns_nobody_can_place(stage: Stage) -> list[dict]:
    worktree = build_worktree_scenario(stage.root, "clean_landed")
    return [stage.bash('git worktree remove "$W"'), stage.bash(f'if true; then git worktree remove "{worktree}"'),
            stage.bash(f'W="{worktree}"; git worktree remove "$W"')]


@case
def committing_on_a_branch_of_ones_own(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    return [stage.bash("git commit -m one"), stage.bash("git commit -m two", agent="a1"),
            stage.bash("git commit -m three")]


@case
def committing_on_a_branch_another_session_holds(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    return [stage.bash("git commit -m one"), stage.bash("git commit -m two", "B"),
            stage.bash("git commit -m three", "B", agent="a1"), stage.bash("git status", "B")]


@case
def committing_where_nobody_can_tell(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    return [stage.bash('cd "$X" && git commit -m x'), stage.bash("git checkout -b topic && git commit -m x"),
            stage.bash("if true; then git commit -m x"), stage.bash("git commit -m x", cwd=stage.root)]


@case
def a_branch_switched_under_the_session(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    toplevel = git_out(["rev-parse", "--show-toplevel"], stage.main)
    claim = {"branch": "earlier", "ts": 1.0, "host": None, "agent": ""}
    (stage.data / "branch-claims.json").write_text(json.dumps({"claims": {toplevel: {SESSIONS["A"]: claim}}}))
    return [stage.bash("git commit -m one"), stage.bash("git commit -m two")]


@case
def committing_on_a_branch_whose_holder_cannot_be_checked(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    toplevel = git_out(["rev-parse", "--show-toplevel"], stage.main)
    claim = {"branch": "master", "ts": time.time() - 7300, "host": None, "agent": ""}
    (stage.data / "branch-claims.json").write_text(json.dumps({"claims": {toplevel: {SESSIONS["A"]: claim}}}))
    return [stage.bash("git commit -m two", "B")]


@case
def dispatching(stage: Stage) -> list[dict]:
    """Unnamed agents: the hint of the first dispatch, the Workflow reminder of the first workflow."""
    init_repo(stage.main)
    stage.briefed("A")
    (stage.config / "loop.md").write_text("what each round does", encoding="utf-8")
    return [
        stage.call("Agent", {"prompt": "look", "description": "d", "subagent_type": "Explore"}, agent="a1"),
        stage.call("Agent", {"prompt": "look", "description": "d", "subagent_type": "Explore"}),
        stage.call("Agent", {"prompt": "look", "description": "d", "subagent_type": "Explore"}),
        stage.call("Workflow", {"script": "await agent('x')"}),
        stage.call("Workflow", {"script": "await agent('x')"}),
        stage.call("Workflow", {"script": "await agent('x')"}, "B"),
    ]


# Named agents: what the database holds decides what is said.


async def _wall(repo: StorageRepository, stage: Stage, *tasks: tuple[str, str]) -> None:
    project = await repo.create_project("main", root_path=os.path.realpath(stage.main))
    team = await repo.create_team("crew", "coordinate", project_id=project.id)
    for title, status in tasks:
        task = await repo.create_task(team.id, title, project_id=project.id)
        await repo.update_task(task.id, status=status)


def _named(stage: Stage, brief: str, **more: str) -> dict:
    return stage.call("Agent", {"prompt": brief, "description": "d", "name": "dev", **more})


@case
def a_named_agent_with_nothing_running(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    return [_named(stage, "修复登录页面的样式问题"), _named(stage, "修复登录页面的样式问题")]


@case
def a_named_agent_for_work_off_the_wall(stage: Stage) -> list[dict]:
    init_repo(stage.main)
    return [_named(stage, "restyle the sidebar icons"), _named(stage, "restyle the sidebar icons"),
            _named(stage, "继续推进用量平衡的功能设计")]


SEEDS = {
    "a_named_agent_with_nothing_running": lambda repo, stage: _wall(repo, stage, ("用量平衡功能设计", "pending")),
    "a_named_agent_for_work_off_the_wall": lambda repo, stage: _wall(repo, stage, ("用量平衡功能设计", "running")),
}
