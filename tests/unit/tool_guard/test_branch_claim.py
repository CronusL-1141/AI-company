"""S5 branch claims (task 3adfedf9), from the payload Claude Code sends to its hook's output.

Every end-to-end case hands a Bash call to the service's judgement (cc_tool_guard) on real
temporary repositories with an isolated HOME and OS data directory, plus branch_claim as the
command line, and reads the claims back from branch-claims.json. A session's host is the Claude
Code process its registry names in <config>/sessions/<pid>.json; the tests stand in for it with
this test process or a child process, registered the way Claude Code registers itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from testlib import home_env

from aiteam.api import cc_config_scope, cc_tool_guard
from aiteam.services.tool_guard import branch_claim as bc

from ..hooks._notice_fakes import data_dir
from ._guarding import NO_HURRY, TOO_LATE
from ._repos import seed_ownership_repo

SRC = Path(__file__).resolve().parents[3] / "src"
CLI = [sys.executable, "-P", "-m", bc.__name__]
needs_ps = pytest.mark.skipif(os.name != "posix" or shutil.which("ps") is None, reason="liveness needs ps")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _new_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    data_dir(path).mkdir()
    for name, value in {**home_env(path), "AITEAM_DATA_DIR": str(data_dir(path)), "LC_ALL": "zh_CN.UTF-8"}.items():
        monkeypatch.setenv(name, value)
    return path


@pytest.fixture()
def repo(tmp_path) -> Path:
    return _new_repo(tmp_path / "repo")


def _register(home: Path, pid: int, session: str) -> None:
    """Claude Code's own registry entry: process `pid` runs `session`."""
    lstart = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True,
                            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}).stdout
    folder = home / ".claude" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": session, "procStart": lstart.strip()}))


class _Host:
    """A stand-in Claude Code process for one session: a child that lives until it is ended."""

    def __init__(self, home: Path, session: str):
        self.proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.pid = self.proc.pid
        _register(home, self.pid, session)

    def exit(self) -> None:
        """The session ends the ordinary way: the process exits."""
        self.proc.communicate(input=b"", timeout=30)

    def kill(self) -> None:
        """Gone at once with no end of any kind, as a crash or a reboot leaves it."""
        self.proc.kill()
        self.proc.wait(timeout=30)


@pytest.fixture()
def hosts():
    started: list[_Host] = []
    yield lambda home, session: started.append(_Host(home, session)) or started[-1]
    for host in started:
        if host.proc.poll() is None:
            host.kill()


def _env(home: Path) -> dict:
    """The environment a user's shell runs the command line in."""
    outside = ("CLAUDE_CODE_SESSION_ID", "AITEAM_DATA_DIR")
    return {name: value for name, value in os.environ.items() if name not in outside} | {
        **home_env(home), "PYTHONPATH": str(SRC)}


def _payload(cwd: Path, session: str, command: str, agent: str = "") -> dict:
    payload = {"session_id": session, "cwd": str(cwd), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": command}, "tool_use_id": f"call-{session}"}
    if agent:
        payload.update(agent_id=agent, agent_type="general-purpose")
    return payload


def _pre(home: Path, cwd: Path, session: str, command: str, agent: str = "", limit=NO_HURRY) -> dict:
    """The hook output for one Bash call of a session that runs from `home`."""
    with cc_config_scope.bound(home / ".claude"):
        return asyncio.run(cc_tool_guard.answer(_payload(cwd, session, command, agent), None, limit))


def _commit(home: Path, cwd: Path, session: str, agent: str = "") -> str:
    """One Bash `git commit` as Claude Code runs it: PreToolUse lets it through, then it lands."""
    command = f"git commit -q --allow-empty -m {session}"
    advisory = _advisory(_pre(home, cwd, session, command, agent))
    subprocess.run(shlex.split(command), cwd=cwd, check=True)
    return advisory


def _store_file(home: Path) -> Path:
    return data_dir(home) / "branch-claims.json"


def _store(home: Path) -> dict:
    path = _store_file(home)
    return json.loads(path.read_text()) if path.exists() else {}


def _claims(home: Path, cwd: Path) -> dict:
    return _store(home).get("claims", {}).get(_git(cwd, "rev-parse", "--show-toplevel"), {})


def _edit_claim(home: Path, cwd: Path, session: str, **change) -> None:
    store = _store(home)
    claim = store["claims"][_git(cwd, "rev-parse", "--show-toplevel")][session]
    for key, value in change.items():
        if key == "age":
            claim["ts"] -= value
        else:
            claim["host"][key] += value
    _store_file(home).write_text(json.dumps(store))


def _identity(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


def _blocked(output: dict) -> str:
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny", output
    return output["hookSpecificOutput"]["additionalContext"]


def _advisory(output: dict) -> str:
    specific = output.get("hookSpecificOutput", {})
    assert "permissionDecision" not in specific, output
    return specific.get("additionalContext", "")


# What the user sees for a block the guard could not pin to a branch (catalog variant `unresolved`).
_UNRESOLVED_LINE = "[AI Team OS] 已拦截提交：没能确定提交会落在哪个仓库或分支，命令未执行"


def _user_line(output: dict) -> str:
    return output["hookSpecificOutput"]["permissionDecisionReason"]


def _cli(home: Path, *args: str):
    return subprocess.run([*CLI, *args], env=_env(home), capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def _cli_from_a_removed_directory(home: Path, gone: Path, *args: str):
    driver = ("import os, runpy, sys; os.chdir(sys.argv[1]); os.rmdir(sys.argv[1]); "
              "sys.argv = sys.argv[2:]; runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)")
    return subprocess.run([sys.executable, "-c", driver, str(gone), bc.__name__, *args], env=_env(home),
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, cwd=gone.parent)


# ---------------------------------------------------------------------------
# The owner is verifiably there: blocked, no expiry, no release
# ---------------------------------------------------------------------------


@needs_ps
def test_live_owner_blocks_past_any_ttl_and_cannot_be_released(home, repo):
    _register(home, os.getpid(), "sess-A")  # this test process stands in for A's Claude Code
    _commit(home, repo, "sess-A")
    assert _claims(home, repo)["sess-A"]["host"]["pid"] == os.getpid()

    reason = _blocked(_pre(home, repo, "sess-B", "git commit -m b"))
    assert f"Claude Code 进程 pid {os.getpid()} 没有退出" in reason
    assert "请让对方结束会话，或请用户处理" in reason and " release " not in reason

    root = _git(repo, "rev-parse", "--show-toplevel")
    refused = _cli(home, "release", "--checkout", root, "--branch", "main", "--owner", "sess-A")
    assert refused.returncode == 1 and "不能释放" in refused.stderr

    _edit_claim(home, repo, "sess-A", age=8 * 24 * 3600)  # past the 24h TTL and the 7-day prune line
    assert "没有退出" in _blocked(_pre(home, repo, "sess-B", "git commit -m b"))
    assert "sess-A" in _claims(home, repo) and _store(home).get("released", []) == []


# ---------------------------------------------------------------------------
# The owner left (§2.3): no end event is needed, the process being gone ends it
# ---------------------------------------------------------------------------


@needs_ps
def test_a_successor_takes_over_once_the_owner_session_exits(home, repo, hosts):
    host = hosts(home, "sess-A")
    _commit(home, repo, "sess-A")
    assert _claims(home, repo)["sess-A"]["host"]["pid"] == host.pid
    _blocked(_pre(home, repo, "sess-B", "git commit -m b"))

    host.exit()
    note = _commit(home, repo, "sess-B")
    assert "进程已经不在" in note and "不拦" in note
    claims = _claims(home, repo)
    assert "sess-A" not in claims and claims["sess-B"]["branch"] == "main"


@needs_ps
@pytest.mark.parametrize("how", ["killed", "pid-reused"])
def test_an_owner_that_vanished_like_a_reboot_does_not_block(home, repo, hosts, how):
    """No end event of any kind: the process was killed, or its pid now names another process."""
    if how == "killed":
        host = hosts(home, "sess-A")
        _commit(home, repo, "sess-A")
        host.kill()
    else:
        _register(home, os.getpid(), "sess-A")
        _commit(home, repo, "sess-A")
        _edit_claim(home, repo, "sess-A", start=-3600)  # the pid is alive, but started at another time
    assert "进程已经不在" in _commit(home, repo, "sess-B")
    assert set(_claims(home, repo)) == {"sess-B"}


@needs_ps
def test_a_refused_commit_claims_until_its_session_exits(home, repo, hosts):
    """Ruling A: a commit attempt that never landed still claims; the owner leaving ends it."""
    host = hosts(home, "sess-A")
    command = "git commit -m nothing-staged"
    _advisory(_pre(home, repo, "sess-A", command))
    assert subprocess.run(shlex.split(command), cwd=repo, capture_output=True).returncode != 0
    assert _claims(home, repo)["sess-A"]["branch"] == "main"
    _blocked(_pre(home, repo, "sess-B", "git commit -m b"))

    host.exit()
    assert "进程已经不在" in _commit(home, repo, "sess-B")


# ---------------------------------------------------------------------------
# Which repository and branch a commit lands on
# ---------------------------------------------------------------------------


@needs_ps
@pytest.mark.parametrize("spelling", ['W="{wt}"; git -C "$W" commit -q --allow-empty -m b',
                                      'W="{wt}" && cd "$W" && git commit -q --allow-empty -m b'],
                         ids=["dash-C", "cd"])
def test_a_literal_assignment_is_judged_by_the_repository_it_names(home, repo, tmp_path, spelling):
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "mine", str(wt))

    assert _advisory(_pre(home, repo, "sess-B", spelling.format(wt=wt))) == ""
    assert _claims(home, wt)["sess-B"]["branch"] == "mine"
    # The other way round: from the worktree, a variable naming the main checkout meets A's claim.
    reason = _blocked(_pre(home, wt, "sess-C", f'W="{repo}"; git -C "$W" commit -m c'))
    assert "「main」" in reason and "会话 sess-A" in reason


@pytest.mark.parametrize("command", ['cd "$X" && git commit -m b', 'git -C "$W" commit -m b'],
                         ids=["cd-variable", "dash-C-variable"])
def test_an_unresolvable_target_repository_blocks(home, repo, command):
    result = _pre(home, repo, "sess-B", command)
    reason = _blocked(result)
    assert "目标仓库判不出，请改写成显式路径再提交" in reason and command.split('"')[1] in reason
    assert _user_line(result) == _UNRESOLVED_LINE
    assert not _store_file(home).exists()


@pytest.mark.parametrize("command", ["git checkout -q -b feature && git commit -m b",
                                     "git switch -c topic; git commit -m b"], ids=["checkout", "switch"])
def test_switching_branches_before_a_commit_on_one_line_blocks(home, repo, command):
    result = _pre(home, repo, "sess-B", command)
    assert "请把切分支和提交拆成两条命令" in _blocked(result)
    assert _user_line(result) == _UNRESOLVED_LINE
    assert not _store_file(home).exists()


def test_a_conditional_reassignment_is_not_trusted(home, repo, tmp_path):
    """`false && W=<elsewhere>` never runs: W still names the repository, now unknown, so it blocks."""
    elsewhere = _new_repo(tmp_path / "elsewhere")
    command = f'W="{repo}"; false && W="{elsewhere}"; git -C "$W" commit -m b'
    assert "目标仓库判不出" in _blocked(_pre(home, repo, "sess-B", command))
    assert not _store_file(home).exists()


@pytest.mark.parametrize("command", ["if git checkout -q topic; then :; fi; git commit -m b",
                                     "{ git checkout -q topic; }; git commit -m b",
                                     "case topic in topic) git checkout -q topic ;; esac; git commit -m b",
                                     "case topic in topic) env git checkout -q topic ;; esac; git commit -m b"],
                         ids=["if", "brace-group", "case", "case-not-headed-by-git"])
def test_a_branch_switch_inside_compound_syntax_blocks(home, repo, command):
    """Leader's ruling: compound-syntax words separate commands, so the switch inside is still seen."""
    _git(repo, "branch", "topic")
    assert "请把切分支和提交拆成两条命令" in _blocked(_pre(home, repo, "sess-B", command))
    assert not _store_file(home).exists()


def test_an_assignment_inside_a_subshell_does_not_leak_out(home, repo, tmp_path):
    """`(:; W=<elsewhere>; :)` changes no W outside: the commit is judged by the W assigned before."""
    elsewhere = _new_repo(tmp_path / "elsewhere")
    command = f'W="{repo}"; (:; W="{elsewhere}"; :); git -C "$W" commit -q --allow-empty -m b'
    _advisory(_pre(home, repo, "sess-B", command))
    assert set(_claims(home, repo)) == {"sess-B"} and _claims(home, elsewhere) == {}


@needs_ps
def test_a_cd_inside_a_subshell_does_not_leak_out(home, repo, tmp_path):
    """The common `(cd sub && run tests); git commit`: the commit runs, and is judged, outside."""
    other = _new_repo(tmp_path / "other")
    _register(home, os.getpid(), "sess-A")
    _commit(home, other, "sess-A")  # a live claim on the directory the subshell visits
    _advisory(_pre(home, repo, "sess-B", f'(cd "{other}" && true); git commit -q --allow-empty -m b'))
    assert set(_claims(home, repo)) == {"sess-B"}


def test_an_absolute_cd_after_a_loop_is_followed(home, repo):
    _advisory(_pre(home, repo, "sess-B",
                   f'for f in a b; do echo $f; done; cd "{repo}" && git commit -q --allow-empty -m b'))
    assert set(_claims(home, repo)) == {"sess-B"}


@needs_ps
def test_a_hash_after_an_escaped_space_hides_no_commit(home, repo):
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    assert "会话 sess-A" in _blocked(_pre(home, repo, "sess-B", "echo x\\ #1 && git commit -m b"))


def test_a_numbered_comment_does_not_count_as_a_bracket(home, repo):
    _advisory(_pre(home, repo, "sess-B", "true\n# 1) 跑测试\ngit commit -q --allow-empty -m b"))
    assert set(_claims(home, repo)) == {"sess-B"}


@pytest.mark.parametrize("definition", ["f () { true; }", "f() { true; }", "f(){ true; }", "function f { true; }"],
                         ids=["name-space-parens", "name-parens", "brace-against-parens", "function-keyword"])
def test_a_function_definition_pairs_up(home, repo, definition):
    _advisory(_pre(home, repo, "sess-B", f"{definition}; git commit -q --allow-empty -m b"))
    assert set(_claims(home, repo)) == {"sess-B"}


def test_a_commit_against_a_closing_bracket_is_judged_where_the_subshell_went(home, repo, tmp_path):
    elsewhere = tmp_path / "plain"
    elsewhere.mkdir()
    _advisory(_pre(home, elsewhere, "sess-B", f'(cd "{repo}" && git commit -q --allow-empty -m b)'))
    assert set(_claims(home, repo)) == {"sess-B"}


def test_a_line_whose_keywords_do_not_pair_up_blocks(home, repo):
    assert "目标仓库判不出" in _blocked(_pre(home, repo, "sess-B", "if true; then git commit -m b"))


def test_an_append_inside_compound_syntax_makes_the_name_unknown(home, repo):
    command = f'W="{repo}"; if true; then W+=/sub; fi; git -C "$W" commit -m b'
    assert "目标仓库判不出" in _blocked(_pre(home, repo, "sess-B", command))


def test_a_cd_inside_compound_syntax_makes_the_directory_unknown(home, repo, tmp_path):
    """`if false; then cd <elsewhere>; fi` never moves: the commit runs here, so the guard must not probe there."""
    elsewhere = _new_repo(tmp_path / "elsewhere")
    command = f'if false; then cd "{elsewhere}"; fi; git commit -m b'
    assert "目标仓库判不出" in _blocked(_pre(home, repo, "sess-B", command))


def test_a_quoted_brace_is_not_compound_syntax(home, repo, tmp_path):
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "mine", str(wt))
    _advisory(_pre(home, repo, "sess-B", f'echo "{{"; W="{wt}"; git -C "$W" commit -q --allow-empty -m b'))
    assert _claims(home, wt)["sess-B"]["branch"] == "mine"


def test_a_loop_that_only_adds_lets_the_commit_through(home, repo):
    command = 'for f in a.txt; do git add "$f"; done; git commit -q --allow-empty -m b'
    _advisory(_pre(home, repo, "sess-B", command))
    assert _claims(home, repo)["sess-B"]["branch"] == "main"


def test_cd_dashdash_does_not_hide_a_runtime_directory(home, repo):
    assert "目标仓库判不出" in _blocked(_pre(home, repo, "sess-B", 'cd -- "$W" && git commit -m b'))


def test_checkout_new_branch_with_a_bare_dashdash_is_a_switch(home, repo):
    reason = _blocked(_pre(home, repo, "sess-B", "git checkout -b topic -- && git commit -m b"))
    assert "请把切分支和提交拆成两条命令" in reason


def test_a_printed_checkout_is_not_a_switch(home, repo):
    _advisory(_pre(home, repo, "sess-B", "echo git checkout main && git commit -q --allow-empty -m b"))
    assert _claims(home, repo)["sess-B"]["branch"] == "main"


def test_restoring_files_before_a_commit_is_not_a_switch(home, repo):
    _advisory(_pre(home, repo, "sess-B", "git checkout -- a.txt && git commit -q --allow-empty -m b"))
    assert _claims(home, repo)["sess-B"]["branch"] == "main"


@needs_ps
def test_every_commit_on_the_line_is_checked(home, repo, tmp_path):
    other = _new_repo(tmp_path / "other")
    _register(home, os.getpid(), "sess-A")
    _commit(home, other, "sess-A")
    command = f"git commit --allow-empty -m mine && cd {other} && git commit --allow-empty -m theirs"
    assert "会话 sess-A" in _blocked(_pre(home, repo, "sess-B", command))
    assert _claims(home, repo) == {}  # the first commit's claim was not kept either


def test_a_git_probe_that_cannot_tell_warns_and_records_nothing(home, repo, tmp_path):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert "检查未能完成，未拦截" in _advisory(_pre(home, not_a_repo, "sess-B", "git commit -m b"))
    _git(repo, "checkout", "-q", "--detach")
    assert "游离 HEAD" in _advisory(_pre(home, repo, "sess-B", "git commit -m b"))
    assert not _store_file(home).exists()


def test_a_check_out_of_time_warns_and_records_nothing(home, repo):
    """Ruling D4: the check could not finish within the budget, so it says so and does not block."""
    _commit(home, repo, "sess-A")  # an unverifiable claim that would otherwise block sess-B
    note = _advisory(_pre(home, repo, "sess-B", "git commit -m b", limit=TOO_LATE))
    assert "检查未能完成，未拦截" in note
    assert set(_claims(home, repo)) == {"sess-A"}


def test_commands_without_a_commit_write_no_claim_state(home, repo):
    for command in ("git status && git log --oneline -3", 'echo "git commit -m x"', "git diff HEAD"):
        assert _advisory(_pre(home, repo, "sess-A", command)) == ""
    assert not _store_file(home).exists()


# ---------------------------------------------------------------------------
# Who the owner is: the session, whichever of its agents commits
# ---------------------------------------------------------------------------


@needs_ps
def test_subagents_commit_on_their_own_session_branch(home, repo, tmp_path):
    """Ruling B: a subagent commits in its session's name, both ways; another session is still blocked."""
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    before = _identity(_store_file(home))
    assert _commit(home, repo, "sess-A", agent="sub1") == ""
    assert _identity(_store_file(home)) == before

    second = _new_repo(tmp_path / "second")
    _commit(home, second, "sess-A", agent="sub2")
    assert _commit(home, second, "sess-A") == ""
    assert "会话 sess-A（子 agent sub2）" in _blocked(_pre(home, second, "sess-B", "git commit -m b"))


@needs_ps
def test_the_same_process_after_clear_is_not_blocked_by_its_old_claim(home, repo):
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    before = _identity(_store_file(home))
    _register(home, os.getpid(), "sess-A2")
    assert _commit(home, repo, "sess-A2") == ""
    assert _identity(_store_file(home)) == before


@needs_ps
def test_a_process_running_another_session_is_not_taken_for_the_host(home, repo):
    _register(home, os.getpid(), "someone-else")
    _commit(home, repo, "sess-A")
    assert _claims(home, repo)["sess-A"]["host"] is None


@needs_ps
def test_a_recorded_host_is_never_cleared_by_an_unverifiable_commit(home, repo, hosts):
    """Its host has left; the same session commits from somewhere nothing can be verified. The claim
    keeps the old host (so it reads as left) instead of turning into a fresh 24h claim."""
    host = hosts(home, "sess-A")
    _commit(home, repo, "sess-A")
    host.exit()
    _commit(home, repo, "sess-A")
    assert _claims(home, repo)["sess-A"]["host"]["pid"] == host.pid
    assert "进程已经不在" in _commit(home, repo, "sess-B")


# ---------------------------------------------------------------------------
# My own claim
# ---------------------------------------------------------------------------


@needs_ps
def test_committing_again_on_my_verified_branch_leaves_the_store_untouched(home, repo):
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    before = _identity(_store_file(home))
    assert _commit(home, repo, "sess-A") == ""
    assert _identity(_store_file(home)) == before


def test_a_branch_switched_under_the_session_warns_and_keeps_the_claim(home, repo):
    _commit(home, repo, "sess-A")
    _git(repo, "checkout", "-q", "-b", "other")
    note = _commit(home, repo, "sess-A")
    assert "「main」" in note and "「other」" in note
    assert _claims(home, repo)["sess-A"]["branch"] == "main"


# ---------------------------------------------------------------------------
# A claim that cannot be verified: 24 hours, and a release command
# ---------------------------------------------------------------------------


def test_an_unverifiable_claim_prints_a_release_command_that_works(home, repo):
    _commit(home, repo, "sess-A")
    reason = _blocked(_pre(home, repo, "sess-B", "git commit -m b"))
    assert "无从核对" in reason and "认领有效到" in reason
    command = next(line for line in reason.splitlines() if " release " in line)
    assert "--owner sess-A" in command and "--by sess-B" in command

    released = subprocess.run(shlex.split(command), env={**_env(home), "CLAUDE_CODE_SESSION_ID": "real-B"},
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert released.returncode == 0, released.stderr
    store = _store(home)
    assert "sess-A" not in store["claims"].get(_git(repo, "rev-parse", "--show-toplevel"), {})
    [entry] = store["released"]
    assert [entry[k] for k in ("owner", "status", "by", "session")] == ["sess-A", "unknown", "sess-B", "real-B"]
    assert _commit(home, repo, "sess-B") == ""


def test_an_unverifiable_claim_lapses_after_a_day(home, repo):
    _commit(home, repo, "sess-A")
    _edit_claim(home, repo, "sess-A", age=25 * 3600)
    assert "已过期" in _commit(home, repo, "sess-B")
    assert set(_claims(home, repo)) == {"sess-B"}


def _release_writes_nothing(home: Path, repo: Path, owner: str) -> None:
    """Design case 7 (Leader's ruling): a void claim is reported as such; no file is written, nothing recorded."""
    before = _identity(_store_file(home))
    root = _git(repo, "rev-parse", "--show-toplevel")
    result = _cli(home, "release", "--checkout", root, "--branch", "main", "--owner", owner)
    assert result.returncode == 0 and "该认领已失效（宿主已离开或已过期），不会拦截，无需释放" in result.stdout
    assert _identity(_store_file(home)) == before and _store(home).get("released", []) == []


def test_an_expired_claim_is_not_released(home, repo):
    _commit(home, repo, "sess-A")
    _edit_claim(home, repo, "sess-A", age=25 * 3600)
    _release_writes_nothing(home, repo, "sess-A")


@needs_ps
def test_a_claim_whose_host_left_is_not_released(home, repo, hosts):
    host = hosts(home, "sess-A")
    _commit(home, repo, "sess-A")
    host.exit()
    _release_writes_nothing(home, repo, "sess-A")
    assert "sess-A" in _claims(home, repo)  # left for the next write that is due to prune


def test_release_without_a_data_directory_creates_none(home, repo):
    """Runtime only resolves the data directory, never creates it (a deliberate design decision)."""
    shutil.rmtree(data_dir(home))
    result = _cli(home, "release", "--checkout", str(repo), "--branch", "main", "--owner", "sess-A")
    assert result.returncode == 0 and "该认领已失效（宿主已离开或已过期），不会拦截，无需释放" in result.stdout
    assert not data_dir(home).exists()


def test_release_from_a_directory_that_was_removed_still_releases(home, repo, tmp_path):
    """Another session removed the worktree the release runs from: recorded as unavailable, not as no data."""
    _commit(home, repo, "sess-A")
    root = _git(repo, "rev-parse", "--show-toplevel")
    gone = tmp_path / "gone"
    gone.mkdir()
    result = _cli_from_a_removed_directory(home, gone, "release", "--checkout", root, "--branch", "main",
                                           "--owner", "sess-A")
    assert result.returncode == 0, result.stdout + result.stderr
    store = _store(home)
    assert "sess-A" not in store["claims"].get(root, {}) and store["released"][-1]["cwd"] == "不可用"


def test_a_relative_checkout_with_the_current_directory_gone_is_an_error(home, repo, tmp_path):
    """Not "void": a relative path cannot be resolved, so nothing is said about the claim and nothing changes."""
    _commit(home, repo, "sess-A")
    gone = tmp_path / "gone"
    gone.mkdir()
    result = _cli_from_a_removed_directory(home, gone, "release", "--checkout", "repo", "--branch", "main",
                                           "--owner", "sess-A")
    assert result.returncode != 0 and "绝对路径" in result.stderr and "已失效" not in result.stdout
    assert "sess-A" in _claims(home, repo)


def test_a_relative_checkout_is_checked_before_the_data_directory(home, repo, tmp_path):
    """Neither the current directory nor the data directory exists: the bad path is reported, not "void"."""
    shutil.rmtree(data_dir(home))
    gone = tmp_path / "gone"
    gone.mkdir()
    result = _cli_from_a_removed_directory(home, gone, "release", "--checkout", "repo", "--branch", "main",
                                           "--owner", "sess-A")
    assert result.returncode != 0 and "绝对路径" in result.stderr and not data_dir(home).exists()


def test_release_names_one_owner_and_a_missing_claim_writes_nothing(home, repo):
    assert _cli(home, "release", "--checkout", str(repo), "--branch", "main").returncode == 2
    result = _cli(home, "release", "--checkout", str(repo), "--branch", "main", "--owner", "sess-A")
    assert result.returncode == 0 and "无需释放" in result.stdout
    assert not _store_file(home).exists()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions that bind")
def test_a_release_that_cannot_be_stored_leaves_no_record(home, repo):
    _commit(home, repo, "sess-A")
    root = _git(repo, "rev-parse", "--show-toplevel")
    data_dir(home).chmod(0o500)
    try:
        failed = _cli(home, "release", "--checkout", root, "--branch", "main", "--owner", "sess-A")
    finally:
        data_dir(home).chmod(0o700)
    assert failed.returncode == 1
    assert "sess-A" in _claims(home, repo) and _store(home).get("released", []) == []


# ---------------------------------------------------------------------------
# A block depends on no write succeeding (the Leader's reading of the design:
# the claim store is not touched; the shared notice log may be, but a failure
# to write it changes nothing)
# ---------------------------------------------------------------------------


def _live_claim_with_a_lapsed_one(home: Path, repo: Path) -> None:
    """A live claim on main, after a lapsed one a write would clean up."""
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    root = _git(repo, "rev-parse", "--show-toplevel")
    store = _store(home)
    lapsed = {"branch": "main", "ts": time.time() - 30 * 3600, "host": None, "agent": ""}
    store["claims"][root] = {"sess-OLD": lapsed, **store["claims"][root]}
    _store_file(home).write_text(json.dumps(store))


@needs_ps
def test_a_block_leaves_the_claim_store_untouched(home, repo):
    _live_claim_with_a_lapsed_one(home, repo)
    before = _identity(_store_file(home))
    _blocked(_pre(home, repo, "sess-B", "git commit -m b"))
    assert _identity(_store_file(home)) == before
    assert sorted(p.name for p in data_dir(home).iterdir() if p.name.startswith("branch-claims")) == [
        "branch-claims.json"]


@needs_ps
@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions that bind")
def test_a_block_holds_when_the_notice_log_cannot_be_written(home, repo):
    _live_claim_with_a_lapsed_one(home, repo)
    (data_dir(home) / "notice-local.cc.jsonl").mkdir()  # the notice log cannot be appended to
    data_dir(home).chmod(0o500)  # nor can anything else in the data directory be written
    try:
        reason = _blocked(_pre(home, repo, "sess-B", "git commit -m b"))
    finally:
        data_dir(home).chmod(0o700)
    assert "[OS BLOCK] 分支所有权冲突" in reason


# ---------------------------------------------------------------------------
# Worktree isolation
# ---------------------------------------------------------------------------


def _claimed_two_hours_ago(home: Path, toplevel: str, session: str, branch: str) -> None:
    claim = {"branch": branch, "ts": time.time() - 7200, "host": None, "agent": ""}
    _store_file(home).write_text(json.dumps({"claims": {toplevel: {session: claim}}}))


class TestCommitBranchOwnership:
    """A claim holds its checkout, and an isolated worktree is another one."""

    def test_worktree_commit_via_cd_not_blocked(self, home, tmp_path):
        """The reported bug: cd into an isolated worktree, commit, get blocked."""
        toplevel, main, wt = seed_ownership_repo(tmp_path)
        _claimed_two_hours_ago(home, toplevel, "agent-OTHER", "feature/claimed")
        cmd = f"cd {wt} && git add . && git commit -m docs"
        # No refusal, no warning: the commit lands on my-own-branch, which
        # nobody else claims - structurally cannot touch feature/claimed.
        assert _advisory(_pre(home, main, "agent-ME", cmd)) == ""

    def test_worktree_commit_via_git_dash_c_not_blocked(self, home, tmp_path):
        toplevel, main, wt = seed_ownership_repo(tmp_path)
        _claimed_two_hours_ago(home, toplevel, "agent-OTHER", "feature/claimed")
        cmd = f"git -C {wt} commit --allow-empty -m docs"
        assert _advisory(_pre(home, main, "agent-ME", cmd)) == ""

    @pytest.mark.parametrize("cmd", [
        pytest.param("mkdir sub && cd sub && git commit -m x", id="cd"),
        pytest.param("mkdir sub && git -C sub commit -m x", id="dash-c"),
    ])
    def test_a_new_directory_inside_a_claimed_checkout_commits_into_it(self, home, tmp_path, cmd):
        """git finds the checkout above the new directory: its claim holds (task 8fd94cd7, final recheck)."""
        toplevel, main, _ = seed_ownership_repo(tmp_path)
        _claimed_two_hours_ago(home, toplevel, "agent-OTHER", "feature/claimed")
        _blocked(_pre(home, main, "agent-ME", cmd))

    def test_a_repository_the_chain_initializes_is_nobodys(self, home, tmp_path):
        toplevel, main, _ = seed_ownership_repo(tmp_path)
        _claimed_two_hours_ago(home, toplevel, "agent-OTHER", "feature/claimed")
        cmd = "mkdir sub && cd sub && git init -q && git commit -m x"
        assert _advisory(_pre(home, main, "agent-ME", cmd)) == ""

    def test_bare_commit_on_others_claim_blocks(self, home, tmp_path):
        """True positive preserved: committing straight onto the main checkout
        whose branch another session holds still hard-blocks."""
        toplevel, main, _ = seed_ownership_repo(tmp_path)
        _claimed_two_hours_ago(home, toplevel, "agent-OTHER", "feature/claimed")
        _blocked(_pre(home, main, "agent-ME", "git commit -m x"))


# ---------------------------------------------------------------------------
# Racing judgements (ruling C: compare-and-swap, no lock)
# ---------------------------------------------------------------------------


def _race(home: Path, repo: Path, sessions: list[str], monkeypatch) -> list[bool]:
    """Judge a commit for each session at once, none writing before all have read; whether each was refused."""
    meeting, first_read, met = threading.Barrier(len(sessions)), bc.read_store, set()

    def read_then_meet():
        result = first_read()
        if threading.get_ident() not in met:  # only the first read waits; a retry reads straight through
            met.add(threading.get_ident())
            meeting.wait(timeout=60)
        return result

    async def judge_all():
        return await asyncio.gather(*(
            cc_tool_guard.answer(_payload(repo, session, "git commit -m x"), None, NO_HURRY) for session in sessions))

    monkeypatch.setattr(bc, "read_store", read_then_meet)
    with cc_config_scope.bound(home / ".claude"):
        outputs = asyncio.run(judge_all())
    monkeypatch.setattr(bc, "read_store", first_read)
    refused = ["permissionDecision" in output.get("hookSpecificOutput", {}) for output in outputs]
    assert len(met) == len(sessions) and sorted(refused) in ([False, False], [False, True]), outputs
    return refused


def _one_winner(home: Path, repo: Path, sessions: list[str], refused: list[bool]) -> None:
    """At most one racer keeps a claim; the other is blocked on its next commit."""
    [winner] = [s for s in _claims(home, repo) if s in sessions]
    loser = next(s for s in sessions if s != winner)
    assert not refused[sessions.index(winner)]
    assert "会话 " + winner in _blocked(_pre(home, repo, loser, "git commit -m again"))


def test_concurrent_first_claims_leave_one_and_the_other_is_blocked_next(home, repo, monkeypatch):
    sessions = ["sess-A", "sess-B"]
    _one_winner(home, repo, sessions, _race(home, repo, sessions, monkeypatch))


def test_racing_successors_of_an_expired_claim_leave_one(home, repo, monkeypatch):
    _commit(home, repo, "sess-A")
    _edit_claim(home, repo, "sess-A", age=25 * 3600)
    sessions = ["sess-B", "sess-C"]
    refused = _race(home, repo, sessions, monkeypatch)
    assert "sess-A" not in _claims(home, repo)
    _one_winner(home, repo, sessions, refused)


# ---------------------------------------------------------------------------
# Checkouts and the 07-10 incident
# ---------------------------------------------------------------------------


@needs_ps
def test_checkouts_with_a_branch_of_the_same_name_are_apart(home, repo, tmp_path):
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(clone, "config", "user.email", "t@example.invalid")
    _git(clone, "config", "user.name", "t")
    _register(home, os.getpid(), "sess-A")
    _commit(home, repo, "sess-A")
    assert _commit(home, clone, "sess-B") == ""
    assert _commit(home, repo, "sess-A") == ""
    assert set(_claims(home, repo)) == {"sess-A"} and set(_claims(home, clone)) == {"sess-B"}


@needs_ps
def test_the_0710_incident_in_one_checkout(home, repo, hosts):
    """A works on feature-x; B, in the same checkout, switches to y and commits; A's next commit
    would land on y, which B holds: blocked, with no file written."""
    _register(home, os.getpid(), "sess-A")
    _git(repo, "checkout", "-q", "-b", "feature-x")
    _commit(home, repo, "sess-A")
    hosts(home, "sess-B")
    _git(repo, "checkout", "-q", "-b", "y")  # B switches the shared checkout
    assert _commit(home, repo, "sess-B") == ""
    before = _identity(_store_file(home))
    reason = _blocked(_pre(home, repo, "sess-A", "git commit -m a"))
    assert "「y」" in reason and "会话 sess-B" in reason
    assert _identity(_store_file(home)) == before
    assert {s: c["branch"] for s, c in _claims(home, repo).items()} == {"sess-A": "feature-x", "sess-B": "y"}


# ---------------------------------------------------------------------------
# In process: start-time tolerance and the compare-and-swap
# ---------------------------------------------------------------------------


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(folder))
    return folder


@needs_ps
def test_a_start_time_within_two_seconds_is_the_same_process():
    procs = bc.Processes()
    started = procs.start(os.getpid())
    assert isinstance(started, float)
    for skew, expected in ((1, bc.ALIVE), (-1, bc.ALIVE), (3, bc.GONE), (-3, bc.GONE)):
        rec = {"branch": "b", "ts": 0, "host": {"pid": os.getpid(), "start": started + skew}}
        assert bc.status(rec, time.time(), procs) == expected, skew
    assert bc.parse_start("Sun Nov  8 09:12:34 2026") == bc.parse_start("Sun Nov 8 09:12:34 2026") is not None


def test_ps_is_bounded_by_the_shared_deadline_alone(monkeypatch):
    """No private cap: with 3 s of the budget left, ps may take them."""
    seen = {}

    def fake_ps(argv, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(argv, 0, stdout="Sat Nov 28 09:12:34 2026\n")

    monkeypatch.setattr(bc.subprocess, "run", fake_ps)
    assert isinstance(bc.Processes(deadline=time.monotonic() + 3.0).start(4242), float)
    assert seen["timeout"] > 2.5
    assert bc.Processes(deadline=time.monotonic() - 0.1).start(4242) == bc.TIMEOUT  # spent: D4


def test_ps_saying_nothing_with_exit_one_is_a_process_gone(monkeypatch):
    """Liveness asks ps only: no second opinion from a signal."""
    monkeypatch.setattr(bc.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr=""))
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)  # a signal would say the pid exists
    assert bc.Processes().start(4242) == bc.GONE


def test_ps_complaining_on_stderr_is_no_answer(monkeypatch):
    """Exit 1 with an error message is ps failing, not ps finding no process: the claim holds."""
    monkeypatch.setattr(bc.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 1, stdout="", stderr="ps: illegal option -- o\n"))
    assert bc.Processes().start(4242) == bc.NO_ANSWER
    assert bc.status({"branch": "b", "ts": 0, "host": {"pid": 4242, "start": 1.0}}, time.time(),
                     bc.Processes()) in bc.HOLDING


def _land_meanwhile(monkeypatch, store_path: Path, claim: dict) -> None:
    """Another session's write lands right after this call's first read (deterministic interleaving)."""
    first_read = bc.read_store

    def read_then_lose_the_race():
        monkeypatch.setattr(bc, "read_store", first_read)
        result = first_read()
        store_path.write_text(json.dumps({"claims": {"/repo": {"sess-OTHER": claim}}}))
        return result

    monkeypatch.setattr(bc, "read_store", read_then_lose_the_race)


def test_a_claim_written_meanwhile_on_the_same_branch_is_judged_again(data, monkeypatch):
    _land_meanwhile(monkeypatch, data / "branch-claims.json",
                    {"branch": "main", "ts": time.time(), "host": None, "agent": ""})
    verdict = bc.check(bc.Committer("sess-ME"), [("/repo", "main")])
    assert "会话 sess-OTHER" in verdict["block"]
    assert set(json.loads((data / "branch-claims.json").read_text())["claims"]["/repo"]) == {"sess-OTHER"}


def test_a_claim_written_meanwhile_on_another_branch_is_kept(data, monkeypatch):
    _land_meanwhile(monkeypatch, data / "branch-claims.json",
                    {"branch": "other", "ts": time.time(), "host": None, "agent": ""})
    verdict = bc.check(bc.Committer("sess-ME"), [("/repo", "main")])
    assert verdict["block"] == "" and verdict["unfinished"] == []
    assert set(json.loads((data / "branch-claims.json").read_text())["claims"]["/repo"]) == {"sess-OTHER", "sess-ME"}
