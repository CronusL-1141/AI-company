"""S4 worktree teardown guard (task 8fd94cd7): what the relaxation lets through and what it closes.

Every case runs on real throwaway repositories and through all the guards of a shell
command (judge.Judging), the way a tool call reaches them; probe counts are taken from
the one git runner they share (look.Look.git). Batches follow the
design doc (docs/worktree-teardown-guard-design.md):
  A1 false allows closed      A2 messages say what and why   A3 timeouts say where the time went
  A4 probes merged            A5 a command the user can paste
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import unicodedata

import pytest
from testlib import BACKGROUND_E2E_LINE, PATCH_AND_TEST_LINE

from aiteam.services.tool_guard import commit_guard, judge, line_walk, look, teardown_guard, teardowns
from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.verdicts import Limit, RefusedError

from ._guarding import HOST, NO_HURRY, TOO_LATE, commit_targets, git_answered_by, judging, plan_teardowns, readings
from ._guarding import guard as _guard

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _git(cwd, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "README.md").write_text("hello\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _worktree(repo, rel: str, branch: str, dirty: bool = False):
    wt = repo / rel
    _git(repo, "worktree", "add", "-q", str(wt), "-b", branch)
    if dirty:
        (wt / "README.md").write_text("changed, never committed\n")
        (wt / "scratch.txt").write_text("never committed\n")
    return wt


def _orphan_branch(repo, name: str) -> str:
    """A branch holding the only copy of one commit; HEAD stays on master."""
    _git(repo, "checkout", "-q", "-b", name)
    (repo / f"{name}.txt").write_text("only here\n")
    _git(repo, "add", f"{name}.txt")
    _git(repo, "commit", "-q", "-m", f"only on {name}")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "master")
    return sha


def _commands(cmd: str, cwd) -> list:
    """The simple commands of the line as its first reading walks them."""
    return readings(cmd, cwd)[0].commands


@pytest.fixture()
def probes():
    """The arguments of every git probe a guard starts, in order."""
    calls: list[list[str]] = []

    def counted(args, cwd, real, **kwargs):
        calls.append(list(args))
        return real(args, cwd, **kwargs)

    with git_answered_by(counted):
        yield calls


def _seconds(run, size: int) -> float:
    """The best of two timed calls of ``run(size)``."""
    best = float("inf")
    for _ in range(2):
        started = time.perf_counter()
        run(size)
        best = min(best, time.perf_counter() - started)
    return best


def assert_linear(run, size: int) -> None:
    """``run(size)`` takes under 8 times what ``run(size // 4)`` takes: linear is 4 times, quadratic 16.

    A ratio, not a wall-clock bound: a CI runner is several times slower than a development
    machine (the 20,000 heredocs below take 0.5 s on one and 2.8 s on the other)."""
    quarter, whole = _seconds(run, size // 4), _seconds(run, size)
    assert whole < 8 * quarter + 0.05, f"{size // 4}: {quarter:.3f}s, {size}: {whole:.3f}s"


def _paste(message: str) -> str:
    """The command a block offers the user to run themselves."""
    found = re.search(r"（Claude 不要执行）：(.+?)$", message.strip())
    assert found, message
    return found.group(1)


# ---------------------------------------------------------------------------
# A1: false allows on master, each one closed
# ---------------------------------------------------------------------------


class TestA1FalseAllowsClosed:
    def test_runtime_operand_beside_a_redirection_blocks(self, tmp_path):
        """`2>&1` used to count as the usable operand, so "$W" was skipped and nothing was probed."""
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        blocked, err, _ = _guard('git worktree remove --force "$W" 2>&1', repo)
        assert blocked and "解析不出" in err

    def test_a_runtime_operand_blocks_even_beside_a_literal_one(self, tmp_path):
        repo = _repo(tmp_path / "main")
        clean = _worktree(repo, ".worktrees/clean", "clean")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        blocked, err, _ = _guard(f'git worktree remove "{clean}" "$b"', repo)
        assert blocked and "$b" in err

    @pytest.mark.parametrize("cmd", [
        pytest.param('cd "$X" && git worktree remove --force wt1', id="cd-variable"),
        pytest.param('git -C "$X" worktree remove --force wt1', id="dash-C-variable"),
    ])
    def test_a_relative_target_in_a_runtime_directory_blocks(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "运行时才确定" in err

    @pytest.mark.parametrize("cmd", [
        pytest.param('cd "$X" && git branch -D feat', id="branch"),
        pytest.param('git -C "$X" update-ref -d refs/heads/feat', id="update-ref"),
    ])
    def test_a_ref_deletion_in_a_runtime_directory_blocks(self, tmp_path, cmd):
        """Probed in the session's repository, the missing branch read as "nothing to lose"."""
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "运行时才确定" in err

    def test_rm_of_a_runtime_entry_inside_dot_worktrees_blocks(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        blocked, err, _ = _guard('rm -rf ".worktrees/$w"', repo)
        assert blocked and "$w" in err

    def test_rm_of_the_dot_worktrees_container_assesses_every_worktree(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/clean", "clean")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        blocked, err, _ = _guard("rm -rf .worktrees", repo)
        assert blocked and "未提交" in err and "dirty" in err

    @pytest.mark.parametrize("cmd", ["rm -rf .worktrees/notes", "rm -rf .worktrees/notes/deep", "rm -rf .worktrees/*",
                                     "rm -rf .worktrees"])
    @pytest.mark.parametrize("ignored", [False, True])
    def test_a_plain_folder_in_the_container_is_no_worktree(self, tmp_path, cmd, ignored):
        """Its files are nobody's uncommitted work: git asked there answers for the repository around it."""
        repo = _repo(tmp_path / "main")
        if ignored:
            (repo / ".git/info/exclude").write_text(".worktrees/\n")
        (repo / ".worktrees/notes/deep").mkdir(parents=True)
        (repo / ".worktrees/notes/deep/a.txt").write_text("scratch\n")
        blocked, err, _ = _guard(cmd, repo)
        assert not blocked, err

    @pytest.mark.parametrize("container", [".worktrees", ".claude/worktrees"])
    def test_a_plain_folder_kept_inside_a_worktree_is_no_worktree(self, tmp_path, container):
        """Work goes on in worktrees: the container that counts is the nearest one, not the one around the worktree."""
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, f"{container}/a", "a", dirty=True)
        (wt / ".worktrees/notes").mkdir(parents=True)
        (wt / ".worktrees/notes/a.txt").write_text("scratch\n")
        blocked, err, _ = _guard("rm -rf .worktrees/notes", wt)
        assert not blocked, err

    @pytest.mark.parametrize("operand", [".worktrees/cc", ".worktrees/cc/wt1", ".worktrees/cc/wt1/src", ".worktrees"])
    def test_a_folder_around_a_worktree_or_inside_one_is_still_assessed(self, tmp_path, operand):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/cc/wt1", "cc/wt1", dirty=True)
        (wt / "src").mkdir()
        (wt / "src/new.py").write_text("never committed\n")
        blocked, err, _ = _guard(f"rm -rf {operand}", repo)
        assert blocked and "未提交" in err

    @pytest.mark.parametrize("operand", [".worktrees/feature", ".worktrees"])
    def test_a_folder_around_another_repositorys_worktree_is_still_assessed(self, tmp_path, operand):
        """One task folder, a worktree of each of the project's repositories in it: this one lists none of theirs."""
        repo, backend = _repo(tmp_path / "main"), _repo(tmp_path / "backend")
        (repo / ".git/info/exclude").write_text(".worktrees/\n")
        (repo / ".worktrees/feature").mkdir(parents=True)
        wt = repo / ".worktrees/feature/backend"
        _git(backend, "worktree", "add", "-q", "-b", "feature", str(wt))
        (wt / "new.py").write_text("never committed\n")
        blocked, _, _ = _guard(f"rm -rf {operand}", repo)
        assert blocked

    @pytest.mark.parametrize("operand", [".worktrees/feature", ".worktrees"])
    @pytest.mark.parametrize("around", ["plain", "bare", "untracked-hidden"])
    def test_a_folder_of_worktrees_is_assessed_whatever_is_around_it(self, tmp_path, around, operand):
        """Repositories side by side, a bare one with its worktrees, one told not to list untracked files: git has
        nothing to say of the folder there, and each worktree in it still holds its own changes."""
        origin, home = _repo(tmp_path / "origin"), tmp_path / "home"
        if around == "plain":
            home.mkdir()
        else:
            _git(tmp_path, "clone", "-q", *(["--bare"] if around == "bare" else []), str(origin), str(home))
            _git(home, "config", "status.showUntrackedFiles", "no")
        (home / ".worktrees/feature").mkdir(parents=True)
        for name in ("clean", "wip"):
            _git(origin, "worktree", "add", "-q", "-b", name, str(home / ".worktrees/feature" / name))
        (home / ".worktrees/feature/wip/new.py").write_text("never committed\n")
        blocked, err, _ = _guard(f"rm -rf {operand}", home)
        assert blocked and "未提交" in err

    def test_a_repository_that_hides_untracked_files_lets_a_folder_of_clean_worktrees_go(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _git(repo, "config", "status.showUntrackedFiles", "no")
        for name in ("one", "two"):
            _worktree(repo, f".worktrees/feature/{name}", name)
        blocked, err, _ = _guard("rm -rf .worktrees/feature", repo)
        assert not blocked, err

    def test_removing_a_worktree_whose_directory_is_gone_clears_its_registration(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, "../gone", "gone")
        shutil.rmtree(wt)
        assert "prunable" in _git(repo, "worktree", "list", "--porcelain")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_only_what_the_deletion_takes_counts_beside_a_kept_secret(self, tmp_path):
        """Git lists a wholly ignored directory as one entry unless told to list all: the `.env` beside stays."""
        repo = _repo(tmp_path / "main")
        _git(repo, "config", "status.showUntrackedFiles", "all")
        _ignore(repo, "local/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "local", ".env")
        _fill(wt / "local/build", "out.o")
        blocked, err, _ = _guard("rm -rf .worktrees/wt1/local/build", repo)
        assert not blocked, err

    @pytest.mark.parametrize("operand", [".worktrees/notes", ".worktrees/feature", ".worktrees"])
    def test_outside_a_repository_what_holds_no_work_goes(self, tmp_path, operand):
        origin, home = _repo(tmp_path / "origin"), tmp_path / "home"
        (home / ".worktrees/notes").mkdir(parents=True)
        (home / ".worktrees/notes/a.txt").write_text("scratch\n")
        _git(origin, "worktree", "add", "-q", "-b", "clean", str(home / ".worktrees/feature/clean"))
        blocked, err, _ = _guard(f"rm -rf {operand}", home)
        assert not blocked, err

    @pytest.mark.parametrize(("real", "typed", "operand"), [
        ("project", "Project", ".worktrees/wt1"),
        (unicodedata.normalize("NFC", "caf\u00e9"), unicodedata.normalize("NFD", "caf\u00e9"), ".worktrees/wt1"),
    ], ids=["letter-case", "unicode-form"])
    def test_a_worktree_reached_by_another_spelling_is_still_assessed(self, tmp_path, real, typed, operand):
        repo = _repo(tmp_path / real)
        _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        if not (tmp_path / typed).is_dir():
            pytest.skip("this file system tells the two spellings apart")
        blocked, err, _ = _guard(f"rm -rf {operand}", tmp_path / typed)
        assert blocked and "未提交" in err

    def test_a_folder_too_large_to_read_through_is_still_assessed(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path / "main")
        (repo / ".worktrees/notes").mkdir(parents=True)
        _fill(repo / ".worktrees/notes", "a", "b", "c")
        monkeypatch.setattr(teardown_guard, "_WALK_LIMIT", 2)
        blocked, _, _ = _guard("rm -rf .worktrees/notes", repo)
        assert blocked

    def test_a_registered_worktree_that_lost_its_git_file_is_still_assessed(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        (wt / ".git").unlink()
        blocked, _, _ = _guard("rm -rf .worktrees/wt1", repo)
        assert blocked

    def test_an_absolute_worktree_in_a_runtime_directory_is_still_assessed(self, tmp_path):
        """Only a target that depends on the unknown directory is unknown."""
        repo = _repo(tmp_path / "main")
        clean = _worktree(repo, ".worktrees/clean", "clean")
        blocked, err, _ = _guard(f'git -C "$X" worktree remove "{clean}"', repo)
        assert not blocked, err


@pytest.mark.parametrize(("cmd", "tokens"), [
    pytest.param("git branch -D feat 2>&1", ["git", "branch", "-D", "feat"], id="fused"),
    pytest.param("git branch -D feat > /dev/null 2> err.log", ["git", "branch", "-D", "feat"], id="separate"),
    pytest.param("git branch -D feat &>/dev/null", ["git", "branch", "-D", "feat"], id="both-streams"),
    pytest.param('git branch -D ">feat"', ["git", "branch", "-D", ">feat"], id="quoted-is-a-word"),
    pytest.param("2>/dev/null git branch -D feat", ["git", "branch", "-D", "feat"], id="leading"),
])
def test_redirections_are_not_operands(cmd, tokens):
    assert _commands(cmd, "/base")[0].tokens == tokens


# ---------------------------------------------------------------------------
# A2: a block says what would be lost, and why a target could not be read
# ---------------------------------------------------------------------------


class TestA2Messages:
    def test_a_dirty_block_lists_the_changes(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        blocked, err, _ = _guard(f"git worktree remove --force {wt}", repo)
        assert blocked and "M README.md" in err and "?? scratch.txt" in err

    def test_a_plain_d_is_not_called_a_force_delete(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        _git(repo, "checkout", "-q", "--detach")
        blocked, err, _ = _guard("git branch -d topic", repo)
        assert blocked and "拒绝删除分支 topic" in err and "强删" not in err

    @pytest.mark.parametrize(("cmd", "why"), [
        pytest.param('git worktree remove "$W"', "W 这一行里没有给它赋值", id="never-assigned"),
        pytest.param('true && W=/x; git worktree remove "$W"', "W 在 && 之后赋值", id="after-and"),
        pytest.param('if true; then W=/x; fi; git worktree remove "$W"', "W 在 if/while/for/case", id="in-a-body"),
        pytest.param('W=$(pwd); git worktree remove "$W"', "W 赋的值含变量、命令替换", id="not-literal"),
        pytest.param('git branch -D "$(git branch --show-current)"', "命令替换的结果", id="substitution"),
    ])
    def test_an_unreadable_target_names_the_variable_and_why(self, tmp_path, cmd, why):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and why in err and "改写" in err

    def test_an_ignored_block_says_how_much_each_entry_holds(self, tmp_path):
        repo = _repo(tmp_path / "main")
        (repo / ".gitignore").write_text(".env\ndata/\n")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-q", "-m", "ignore")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / ".env").write_text("SECRET=1\n")
        (wt / "data").mkdir()
        (wt / "data" / "a.csv").write_text("1,2\n")
        (wt / "data" / "b.csv").write_text("3,4\n")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "data/（2 个文件，" in err and ".env（" in err


# ---------------------------------------------------------------------------
# A3: a timeout says what the machine was doing
# ---------------------------------------------------------------------------


def test_a_timeout_names_the_load_and_every_probe(tmp_path):
    repo = _repo(tmp_path / "main")
    wt = _worktree(repo, ".worktrees/wt1", "wt1")
    seen = look.Look(time.monotonic() + 60)

    def spends_the_budget(args, cwd, real, **kwargs):
        answer = real(args, cwd, **kwargs)
        seen.deadline = time.monotonic() - 1  # this probe took the rest of the budget
        return answer

    with git_answered_by(spends_the_budget), pytest.raises(RefusedError) as refused:
        teardown_guard.Assessment(seen, HOST, NO_HURRY).teardowns([(str(wt), "删除 worktree")])
    message = refused.value.refusal.message
    assert refused.value.refusal.variant == "timeout"
    assert "已完成的探测：rev-parse" in message and f"超时时正在评估：{wt}" in message
    assert "整机负载" in message and "核" in message


# ---------------------------------------------------------------------------
# A4: probes merged, criterion unchanged
# ---------------------------------------------------------------------------


class TestA4ProbeEconomy:
    def test_thirteen_merged_branches_take_three_probes(self, tmp_path, probes):
        """13 branches cost 56 probes and ran past the budget on a loaded machine."""
        repo = _repo(tmp_path / "main")
        names = [f"b{i}" for i in range(13)]
        for name in names:
            _git(repo, "branch", name)
        blocked, err, _ = _guard("git branch -D " + " ".join(names), repo)
        assert not blocked, err
        assert len(probes) <= 3, probes

    def test_an_attached_clean_worktree_takes_three_blocking_probes(self, tmp_path, probes):
        """Which worktree git takes the operand for, where its git state lives, its status; the note comes last."""
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        blocked, err, notes = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err
        first = [c[0] if c[0] != "--no-optional-locks" else c[1] for c in probes[:3]]
        assert first == ["worktree", "rev-parse", "status"], probes
        assert len(probes) <= 5, probes
        assert notes and "wt1" in notes[0]

    def test_one_orphan_among_many_is_still_named(self, tmp_path):
        repo = _repo(tmp_path / "main")
        for i in range(5):
            _git(repo, "branch", f"keep{i}")
        sha = _orphan_branch(repo, "lost")
        blocked, err, _ = _guard("git branch -D keep0 keep1 lost keep2", repo)
        assert blocked and "lost" in err and sha[:7] in err


# ---------------------------------------------------------------------------
# A5: the block offers the command, and the command does what it says
# ---------------------------------------------------------------------------


class TestA5PasteableCommand:
    def test_the_offered_command_removes_the_worktree(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1", dirty=True)
        blocked, err, _ = _guard(f"git worktree remove {wt}", tmp_path)
        assert blocked
        subprocess.run(_paste(err), shell=True, check=True, cwd=str(tmp_path / ".."), capture_output=True)
        assert not wt.exists()
        assert str(wt) not in _git(repo, "worktree", "list")

    def test_the_offered_command_deletes_the_branch(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "lost")
        blocked, err, _ = _guard("git branch -D lost", repo)
        assert blocked
        subprocess.run(_paste(err), shell=True, check=True, cwd=str(tmp_path), capture_output=True)
        assert _git(repo, "branch", "--list", "lost") == ""


# ---------------------------------------------------------------------------
# D5: a literal for loop is read as the commands it stands for (shared with S5)
# ---------------------------------------------------------------------------


def _plan(cmd: str, cwd) -> tuple[list[str], list[str], list[str]]:
    """(teardown directories and worktree operands, deleted refnames, undetermined reasons), nothing probed."""
    plan = plan_teardowns(cmd, cwd)
    targets = [t for t, _via in plan.teardowns] + [os.path.join(c, op) for c, op in plan.removals]
    return targets, [d[1] for d in plan.deletions], [reason for reason, _what in plan.undetermined]


class TestD5LiteralLoops:
    def test_each_value_is_a_target_and_a_dirty_one_blocks(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/a", "a")
        _worktree(repo, ".worktrees/b", "b", dirty=True)
        cmd = 'for w in a b; do git worktree remove ".worktrees/$w" 2>&1 | tail -1; done'
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "未提交" in err and str(repo / ".worktrees" / "b") in err

    def test_clean_literal_loop_passes(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/a", "a")
        _worktree(repo, ".worktrees/b", "b")
        blocked, err, _ = _guard("for w in a b; do git worktree remove .worktrees/$w; done", repo)
        assert not blocked, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("for w in $LIST; do git branch -D $w; done", id="variable-list"),
        pytest.param("for w in wt-*; do git branch -D $w; done", id="glob"),
        pytest.param("for w in a{1,2}; do git branch -D $w; done", id="braces"),
        pytest.param("for w in a b; do read w; git branch -D $w; done", id="read-in-body"),
        pytest.param("for w in a b; do printf -v w %s c; git branch -D $w; done", id="printf-v-in-body"),
        pytest.param("for w in " + " ".join(f"b{i}" for i in range(33)) + "; do git branch -D $w; done",
                     id="thirty-three-values"),
    ])
    def test_a_loop_that_is_not_plain_literal_stays_unknown(self, tmp_path, cmd):
        _teardowns, refs, undetermined = _plan(cmd, tmp_path)
        assert not refs and undetermined, (refs, undetermined)

    @pytest.mark.parametrize(("cmd", "expected"), [
        pytest.param("for w in a b; do git branch -D $w; done | tail -1", ["a", "b"], id="in-a-pipeline"),
        pytest.param("true || for w in a b; do git branch -D $w; done", ["a", "b"], id="after-or"),
        pytest.param("cd . && for w in a b; do git branch -D $w; done", ["a", "b"], id="after-and"),
        pytest.param("if true; then for w in a b; do git branch -D $w; done; fi", ["a", "b"], id="inside-if"),
        pytest.param("f() { for w in a b; do git branch -D $w; done; }", ["a", "b"], id="in-a-function"),
        pytest.param("(for w in a b; do git branch -D $w; done)", ["a", "b"], id="in-a-subshell"),
        pytest.param("for w in a b; do git branch -D $w || break; done", ["a", "b"], id="break-in-body"),
        pytest.param("for w in a b; do w=c; git branch -D $w; done", ["c", "c"], id="reassigned-in-body"),
    ])
    def test_the_body_is_read_per_value_wherever_the_loop_stands(self, tmp_path, cmd, expected):
        """A loop that does not run does not run its body: reading the body per value is always safe."""
        _teardowns, refs, undetermined = _plan(cmd, tmp_path)
        assert refs == [f"refs/heads/{name}" for name in expected] and not undetermined, (refs, undetermined)

    def test_values_need_not_be_absolute_and_derived_names_follow(self, tmp_path):
        cmd = 'for w in a b; do p=".worktrees/$w"; git worktree remove --force "$p"; git branch -D "wt-$w"; done'
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/a", "wt-a")
        _worktree(repo, ".worktrees/b", "wt-b")
        teardowns, refs, undetermined = _plan(cmd, repo)
        assert not undetermined
        assert teardowns == [str(repo / ".worktrees" / "a"), str(repo / ".worktrees" / "b")]
        assert refs == ["refs/heads/wt-a", "refs/heads/wt-b"]

    def test_nested_literal_loops_unroll_both(self, tmp_path):
        _t, refs, undetermined = _plan("for a in x y; do for b in 1 2; do git branch -D $a-$b; done; done", tmp_path)
        assert not undetermined
        assert refs == ["refs/heads/x-1", "refs/heads/x-2", "refs/heads/y-1", "refs/heads/y-2"]

    def test_a_cd_inside_the_body_still_makes_the_directory_unknown(self, tmp_path):
        _t, refs, undetermined = _plan("for d in a b; do cd $d && git branch -D old; done", tmp_path)
        assert not refs and any("运行时才确定" in reason for reason in undetermined)

    def test_after_and_the_body_is_read_but_the_variable_ends_with_the_loop(self, tmp_path):
        """`cd /x && for ...; done; git branch -D "$w"`: the body runs only if cd did; after it, w is unknown."""
        cmd = f"cd {tmp_path} && for w in a; do git branch -D $w; done; git branch -D $w"
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert refs == ["refs/heads/a"] and any("循环可能没执行" in reason for reason in undetermined)

    def test_cd_then_a_loop_assesses_every_target(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/a", "a")
        _worktree(repo, ".worktrees/b", "b", dirty=True)
        cmd = f'cd "{repo}" && for w in a b; do git worktree remove ".worktrees/$w"; done'
        blocked, err, _ = _guard(cmd, tmp_path)
        assert blocked and "未提交" in err and str(repo / ".worktrees" / "b") in err
        (repo / ".worktrees" / "b" / "scratch.txt").unlink()
        _git(repo / ".worktrees" / "b", "checkout", "-q", "--", "README.md")
        blocked, err, _ = _guard(cmd, tmp_path)
        assert not blocked, err

    def test_s5_reads_the_commit_directory_through_the_loop(self, tmp_path):
        targets = commit_targets(f"for d in {tmp_path}; do git -C $d commit -m x; done", "/base")
        assert targets == [{"cwd": str(tmp_path), "unresolved": "", "after_switch": False}]

    def test_s5_still_sees_a_branch_switch_in_an_unrolled_body(self, tmp_path):
        targets = commit_targets("for b in topic; do git checkout $b; done; git commit -m x", str(tmp_path))
        assert targets[0]["after_switch"] is True


# ---------------------------------------------------------------------------
# D1-D3: ignored content that is not the only copy of anything
# ---------------------------------------------------------------------------

MANIFEST = ".aiteam-regenerable"


def _ignore(repo, *patterns: str, manifest: str | None = None) -> None:
    (repo / ".gitignore").write_text("".join(p + "\n" for p in patterns))
    _git(repo, "add", ".gitignore")
    if manifest is not None:
        (repo / MANIFEST).write_text(manifest)
        _git(repo, "add", MANIFEST)
    _git(repo, "commit", "-q", "-m", "ignore rules")


def _fill(directory, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text(f"{name}\n")


class TestD2BuiltinNames:
    @pytest.mark.parametrize("name", ["test-results", "playwright-report", ".hypothesis"])
    def test_tool_output_directories_are_regenerable(self, tmp_path, name):
        repo = _repo(tmp_path / "main")
        _ignore(repo, f"{name}/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / name, "trace.zip")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_screenshots_still_count(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "screenshots/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "screenshots", "home.png")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "screenshots/（1 个文件" in err


class TestD3LinksAndCollapsedDirectories:
    def test_a_collapsed_ignored_directory_holding_only_a_link_passes(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "data/raw")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "data").mkdir()
        (wt / "data" / "raw").symlink_to(repo)
        (wt / "data" / "empty").mkdir()
        blocked, err, notes = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err
        assert any("data/raw →" in note and "软链" in note for note in notes), notes

    def test_an_untracked_link_is_no_uncommitted_work(self, tmp_path):
        """`node_modules/` does not match a link to a directory: git shows it as `?? node_modules`."""
        repo = _repo(tmp_path / "main")
        _ignore(repo, "node_modules/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "node_modules").symlink_to(repo)
        assert "?? node_modules" in _git(wt, "status", "--porcelain")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_an_untracked_directory_of_links_only_passes(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "links").mkdir()
        (wt / "links" / "a").symlink_to(repo)
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_a_real_file_beside_the_link_still_blocks(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "data/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "data").mkdir()
        (wt / "data" / "raw").symlink_to(repo)
        (wt / "data" / "notes.csv").write_text("only copy\n")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "data/notes.csv" in err

    def test_a_directory_past_the_descent_limit_counts_whole(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "data/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "data").mkdir()
        for i in range(6):
            (wt / "data" / f"l{i}").symlink_to(repo)
        monkeypatch.setattr(teardown_guard, "_WALK_LIMIT", 5)
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "data/" in err


class TestD1RepositoryManifest:
    def test_a_listed_ignored_directory_passes_and_is_reported(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "app/web/screenshots/", manifest="# regenerated by the e2e run\napp/web/screenshots\n")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "app" / "web" / "screenshots", "a.png", "b.png")
        blocked, err, notes = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err
        assert any("app/web/screenshots/（2 个文件" in note and MANIFEST in note for note in notes), notes

    def test_any_depth_entry(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "out/", manifest="**/out\n")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "pkg" / "a" / "out", "bundle.js")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_the_main_checkouts_committed_manifest_counts_too(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "var/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")  # branched before the manifest existed
        (repo / MANIFEST).write_text("var\n")
        _git(repo, "add", MANIFEST)
        _git(repo, "commit", "-q", "-m", "manifest")
        _fill(wt / "var", "cache.db")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err

    def test_an_uncommitted_manifest_in_the_main_checkout_does_not_count(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "var/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (repo / MANIFEST).write_text("var\n")  # never committed
        _fill(wt / "var", "cache.db")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "var/" in err

    def test_an_edited_manifest_in_the_target_makes_it_dirty(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "var/", manifest="out\n")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / MANIFEST).write_text("out\nvar\n")
        _fill(wt / "var", "cache.db")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "未提交" in err

    def test_it_never_covers_untracked_files(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "unrelated/", manifest="app/web/screenshots\n")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "app" / "web" / "screenshots", "a.png")  # not ignored: untracked
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "未提交" in err

    @pytest.mark.parametrize("entry", [".", "*", "**", "**/", "../var", "/var", "var/*.db", "a/../var", "./var"])
    def test_entries_that_would_cover_too_much_are_refused(self, entry):
        manifest = teardown_guard._parse_manifest([f"{entry}\n# note\n\nvar/cache\n**/out/\n"])
        assert manifest.refused == (entry,)
        assert manifest.exact == ("var/cache",) and manifest.anywhere == (("out",),)

    def test_a_refused_entry_is_named_in_the_block(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "var/", manifest="**\n")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        _fill(wt / "var", "cache.db")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "var/" in err and "被拒" in err and "**" in err


# ---------------------------------------------------------------------------
# D4: a plain `branch -d` with HEAD attached is left to git's own merge check
#
# git refuses `branch -d` unless the branch is merged into HEAD or into its
# upstream. Attached, both are refs that outlive the deletion, so git's check and
# S4's reachability criterion agree. The three boundaries below are pinned on
# real git first, then the guard's answer to each. A ref the line also deletes in
# a forced form anywhere is never left to git.
# ---------------------------------------------------------------------------


def _deleted(repo, *args: str) -> bool:
    """Run the real deletion: did git delete the branch?"""
    return subprocess.run(["git", "branch", *args], cwd=str(repo), capture_output=True).returncode == 0


def _reachable_from_a_ref(repo, sha: str) -> bool:
    return _git(repo, "rev-list", sha, "--not", "--branches", "--remotes", "--tags") == ""


def _with_remote(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    repo = _repo(tmp_path / "main")
    _git(repo, "remote", "add", "origin", str(remote))
    return repo


class TestD4PlainDeleteFastPath:
    def test_attached_and_merged_takes_two_probes(self, tmp_path, probes):
        repo = _repo(tmp_path / "main")
        _git(repo, "branch", "topic")
        blocked, err, _ = _guard("git branch -d topic", repo)
        assert not blocked, err
        assert [c[0] for c in probes] == ["rev-parse", "symbolic-ref"], probes
        assert _deleted(repo, "-d", "topic")

    def test_attached_and_unmerged_passes_and_git_refuses_it(self, tmp_path):
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, _ = _guard("git branch -d topic", repo)
        assert not blocked, err
        assert not _deleted(repo, "-d", "topic")
        assert _reachable_from_a_ref(repo, sha)

    def test_merge_then_delete_on_one_line_passes(self, tmp_path):
        """`git merge --ff-only X && git branch -d X`: judged before the merge, git's check runs after it."""
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        blocked, err, _ = _guard("git merge --ff-only topic && git branch -d topic", repo)
        assert not blocked, err

    def test_detached_head_takes_the_full_probe(self, tmp_path):
        """Boundary 1: merged into a detached HEAD only, git deletes it and the commit hangs off HEAD alone."""
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        _git(repo, "checkout", "-q", "--detach", "topic")
        (repo / "detached.txt").write_text("on no branch\n")
        _git(repo, "add", "detached.txt")
        _git(repo, "commit", "-q", "-m", "detached work")
        pinned = tmp_path / "pinned"
        subprocess.run(["cp", "-R", str(repo), str(pinned)], check=True)
        assert _deleted(pinned, "-d", "topic")  # git's own check lets it go
        assert not _reachable_from_a_ref(pinned, sha)
        blocked, err, _ = _guard("git branch -d topic", repo)
        assert blocked and "topic" in err and sha[:7] in err

    def test_merged_into_its_upstream_only(self, tmp_path):
        """Boundary 2: git accepts a branch merged into its upstream; that ref outlives the deletion."""
        repo = _with_remote(tmp_path)
        sha = _orphan_branch(repo, "topic")
        _git(repo, "push", "-q", "-u", "origin", "topic")
        blocked, err, _ = _guard("git branch -d topic", repo)
        assert not blocked, err
        assert _deleted(repo, "-d", "topic") and _reachable_from_a_ref(repo, sha)

    def test_the_upstream_deleted_on_the_same_line_still_blocks(self, tmp_path):
        repo = _with_remote(tmp_path)
        _orphan_branch(repo, "topic")
        _git(repo, "push", "-q", "-u", "origin", "topic")
        blocked, err, _ = _guard("git branch -d topic; git branch -D -r origin/topic", repo)
        assert blocked and "origin/topic" in err

    def test_remote_tracking_deletion_takes_the_full_probe(self, tmp_path):
        """Boundary 3: `-r` deletes a remote-tracking ref with no merge check at all."""
        repo = _with_remote(tmp_path)
        sha = _orphan_branch(repo, "topic")
        _git(repo, "push", "-q", "origin", "topic")
        _git(repo, "branch", "-q", "-D", "topic")
        pinned = tmp_path / "pinned"
        subprocess.run(["cp", "-R", str(repo), str(pinned)], check=True)
        assert _deleted(pinned, "-d", "-r", "origin/topic")  # unmerged, deleted anyway
        assert not _reachable_from_a_ref(pinned, sha)
        for cmd in ("git branch -d -r origin/topic", "git branch -dr origin/topic"):
            blocked, err, _ = _guard(cmd, repo)
            assert blocked and "origin/topic" in err, cmd

    @pytest.mark.parametrize("cmd", [
        pytest.param("git branch -d -f topic", id="force-flag"),
        pytest.param("git branch --delete --force topic", id="long-force"),
        pytest.param("git branch -d -q -f topic", id="quiet-and-force"),
        pytest.param("git branch -d topic || git branch -D topic", id="or-force-fallback"),
        pytest.param("git branch -d topic; git branch -df topic", id="later-combined-force"),
        pytest.param("git branch -D topic; git branch -d topic", id="force-before-plain"),
    ])
    def test_a_ref_deleted_in_a_forced_form_anywhere_is_probed(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and sha[:7] in err

    def test_a_plain_delete_still_counts_as_doomed_beside_a_forced_one(self, tmp_path):
        """`-d topic` is left to git, yet `-D topic-copy` may not count on topic to vouch for it."""
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        _git(repo, "branch", "topic-copy", "topic")
        blocked, err, _ = _guard("git branch -d topic; git branch -D topic-copy", repo)
        assert blocked and "topic-copy" in err and sha[:7] in err


# ---------------------------------------------------------------------------
# Review 1 rework: false allows found by the cross review, each pinned
# ---------------------------------------------------------------------------


class TestReview1Rework:
    @pytest.mark.parametrize("cmd", [
        pytest.param("git worktree remove --force .worktrees/dirty>/dev/null", id="glued-stdout"),
        pytest.param("git worktree remove --force .worktrees/dirty2>/dev/null", id="glued-name-ending-in-digit"),
        pytest.param('git worktree remove --force ".worktrees/dirty">/dev/null', id="quoted-then-glued"),
        pytest.param("git worktree remove --force .worktrees/dirty>|/dev/null", id="glued-clobber"),
        pytest.param("git worktree remove --force .worktrees/dirty&>/dev/null", id="glued-both-streams"),
        pytest.param("git worktree remove --force .worktrees/dirty 2>>err.log", id="fd-append"),
    ])
    def test_a_redirection_glued_to_the_operand_is_no_operand(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        _worktree(repo, ".worktrees/dirty2", "dirty2", dirty=True)
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "未提交" in err, err

    def test_a_clobber_redirection_does_not_cut_the_command(self, tmp_path):
        """`>|` is a redirection, not a pipe: the operand after it still belongs to the deletion."""
        repo = _repo(tmp_path / "main")
        _git(repo, "branch", "clean")
        blocked, err, _ = _guard('git branch -D clean >|/dev/null "$b"', repo)
        assert blocked and "$b" in err

    def test_a_unique_path_suffix_names_the_worktree_as_git_reads_it(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/s4-relax", "s4-relax", dirty=True)
        _worktree(repo, ".worktrees/a/twin", "twin-a", dirty=True)
        _worktree(repo, ".worktrees/b/twin", "twin-b")
        _worktree(repo, ".worktrees/c/spare", "spare")
        assert subprocess.run(["git", "worktree", "remove", "c/spare"], cwd=str(repo)).returncode == 0  # git's reading
        for cmd, name in (("git worktree remove --force s4-relax", "s4-relax"),
                          ("git worktree remove --force a/twin", "a/twin")):
            blocked, err, _ = _guard(cmd, repo)
            assert blocked and "未提交" in err and name in err, cmd
        blocked, err, _ = _guard("git worktree remove --force b/twin", repo)
        assert not blocked, err

    def test_a_worktree_list_that_cannot_be_read_blocks(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/wt1", "wt1")

        def no_list(args, cwd, real, **kwargs):
            return (look.DID_NOT_RUN, "") if args[:2] == ["worktree", "list"] else real(args, cwd, **kwargs)

        with git_answered_by(no_list):
            blocked, err, _ = _guard("git worktree remove wt1", repo)
        assert blocked and "无法" in err

    def test_refs_deleted_from_two_directories_of_one_repository_cannot_vouch_for_each_other(self, tmp_path):
        repo = _repo(tmp_path / "main")
        (repo / "src").mkdir()
        sha = _orphan_branch(repo, "a")
        _git(repo, "branch", "b", "a")
        blocked, err, _ = _guard("git branch -D a; git -C src branch -D b", repo)
        assert blocked and sha[:7] in err

    @pytest.mark.parametrize("manifest", [
        pytest.param("# x\r\ncache/\r\n", id="crlf"),
        pytest.param("﻿cache\n", id="bom"),
        pytest.param("cache", id="no-final-newline"),
    ])
    def test_manifest_line_endings_do_not_bleed_into_other_records(self, tmp_path, manifest):
        """With no manifest in the main checkout, cat-file prints a `missing` record right after this one."""
        repo = _repo(tmp_path / "main")
        _ignore(repo, "cache/", "m/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / MANIFEST).write_bytes(manifest.encode("utf-8"))
        _git(wt, "add", MANIFEST)
        _git(wt, "commit", "-q", "-m", "manifest on the branch only")
        _fill(wt / "cache", "a.bin")
        blocked, err, notes = _guard(f"git worktree remove {wt}", repo)
        assert not blocked, err
        assert any("cache/" in note and MANIFEST in note for note in notes), notes
        _fill(wt / "m", "only-copy.txt")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo)
        assert blocked and "m/" in err

    @pytest.mark.parametrize("cmd", [
        pytest.param("w=protected; true ||\nfor w in clean; do :; done; git branch -D \"$w\"", id="or-then-newline"),
        pytest.param("w=protected; true && for w in clean; do :; done; git branch -D \"$w\"", id="after-and"),
        pytest.param("w=protected; echo x | for w in clean; do :; done; git branch -D \"$w\"", id="in-a-pipeline"),
        pytest.param("w=protected; if true; then for w in clean; do :; done; fi; git branch -D \"$w\"", id="inside-if"),
        pytest.param("w=protected; f() { for w in clean; do :; done; }; git branch -D \"$w\"", id="in-a-function"),
        pytest.param("w=protected; for w in clean; do break; done; git branch -D \"$w\"", id="break"),
        pytest.param("for w in clean; do printf -v w %s protected; done; git branch -D \"$w\"", id="printf-v"),
        pytest.param("for w in clean; do let w=1; done; git branch -D \"$w\"", id="let"),
        pytest.param("for w in clean; do declare w=protected; done; git branch -D \"$w\"", id="declare"),
        pytest.param("for w in clean; do export w=protected; done; git branch -D \"$w\"", id="export"),
        pytest.param("for w in clean; do mapfile w < list; done; git branch -D \"$w\"", id="mapfile"),
    ])
    def test_after_a_loop_that_may_not_run_or_rebinds_the_variable_is_unknown(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert "refs/heads/clean" not in refs and undetermined, (refs, undetermined)

    def test_a_loop_in_a_subshell_leaves_the_outer_value_alone(self, tmp_path):
        """What a subshell assigns is gone at its `)`: w is still the value it had before."""
        _t, refs, undetermined = _plan('w=protected; (for w in clean; do :; done); git branch -D "$w"', tmp_path)
        assert refs == ["refs/heads/protected"] and not undetermined, (refs, undetermined)

    @pytest.mark.parametrize("cmd", [
        pytest.param("w=protected; for w in clean; do :; done; git branch -D \"$w\"", id="top-level"),
        pytest.param("w=protected; (for w in clean; do :; done; git branch -D \"$w\")", id="same-subshell"),
        pytest.param("for x in 1; do for w in clean; do :; done; git branch -D \"$w\"; done", id="same-outer-body"),
    ])
    def test_after_a_loop_that_ran_to_its_end_at_the_same_level_the_variable_holds_the_last_value(
            self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert refs == ["refs/heads/clean"] and not undetermined, (refs, undetermined)

    def test_s5_does_not_take_a_skipped_loop_for_the_commit_directory(self, tmp_path):
        cmd = f'w=/elsewhere; true ||\nfor w in {tmp_path}; do :; done; git -C "$w" commit -m x'
        assert commit_targets(cmd, "/base")[0]["unresolved"]

    def test_s5_reads_the_commit_directory_in_a_loop_body_after_and(self, tmp_path):
        targets = commit_targets(f"cd /x && for d in {tmp_path}; do git -C $d commit -m x; done", "/base")
        assert targets == [{"cwd": str(tmp_path), "unresolved": "", "after_switch": False}]

    def test_s5_does_not_trust_printf_v(self, tmp_path):
        cmd = f'W={tmp_path}; printf -v W %s /elsewhere; git -C "$W" commit -m x'
        assert commit_targets(cmd, "/base")[0]["unresolved"]

    def test_a_walk_stops_reading_a_directory_at_the_limit(self, tmp_path, monkeypatch):
        big = tmp_path / "big"
        big.mkdir()
        for i in range(200):
            (big / f"f{i}").write_text("x")
        monkeypatch.setattr(teardown_guard, "_WALK_LIMIT", 5)
        read = []
        real_scandir = teardown_guard.os.scandir

        class Counting:
            def __init__(self, path):
                self.it = real_scandir(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.it.close()

            def __iter__(self):
                for entry in self.it:
                    read.append(entry.name)
                    yield entry

            def close(self):
                self.it.close()

        monkeypatch.setattr(teardown_guard.os, "scandir", Counting)
        assert teardown_guard._tally(str(big))[2] is True
        assert len(read) <= 6, len(read)
        read.clear()
        holdings = teardown_guard._Holdings(str(tmp_path), lambda: teardown_guard._parse_manifest([]))
        assert holdings._walk("big", ignored=True) == ["big"]
        assert len(read) <= 6, len(read)


# ---------------------------------------------------------------------------
# Review 2 rework: each rule applied at every place it belongs
# ---------------------------------------------------------------------------


class TestReview2Rework:
    def test_head_is_judged_where_each_plain_delete_runs(self, tmp_path):
        """`-d x` where HEAD is attached may not vouch for `-C <detached worktree> -d x` in the same repository."""
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        detached = tmp_path / "detached"
        _git(repo, "worktree", "add", "-q", "--detach", str(detached), "topic")
        blocked, err, _ = _guard(f'git branch -d topic; git -C "{detached}" branch -d topic', repo)
        assert blocked and sha[:7] in err

    @pytest.mark.parametrize("cmd", [
        pytest.param('git >"/dev/null" worktree remove --force s4-relax', id="quoted-target-before-subcommand"),
        pytest.param("git 2>'/dev/null' -C . worktree remove --force s4-relax", id="before-a-global-option"),
        pytest.param('git -C . worktree >"/dev/null" remove --force s4-relax', id="between-subcommand-words"),
        pytest.param('git worktree remove --force s4-relax 2>"err log"', id="quoted-target-after"),
    ])
    def test_a_redirection_anywhere_in_the_command_is_set_aside_first(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/s4-relax", "s4-relax", dirty=True)
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "未提交" in err, err

    def test_a_quoted_redirection_target_is_no_word_of_the_command(self):
        commands = _commands('git >"/dev/null" worktree remove x', "/base")
        assert commands[0].tokens == ["git", "worktree", "remove", "x"]

    def test_an_operand_git_may_read_but_the_guard_cannot_blocks(self, tmp_path):
        """A worktree operand the guard resolves to nothing, unless git would find nothing either."""
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/wt1", "wt1")

        def assess(operand: str) -> list[str]:
            return teardown_guard.assess(look.Look(), [], [], removals=[(str(repo), operand)], host=HOST,
                                         limit=NO_HURRY, why="")

        with pytest.raises(RefusedError) as refused:
            assess(">/dev/null")
        assert refused.value.refusal.variant == "unverified"
        assert assess("no-such-worktree") == []

    @pytest.mark.parametrize("cmd", [
        pytest.param('for w in clean; do IFS= read -r w <<< protected; git branch -D "$w"; done', id="prefixed-read"),
        pytest.param('for w in clean; do command read -r w <<< protected; git branch -D "$w"; done', id="command-read"),
        pytest.param('for w in clean; do builtin read w <<< protected; git branch -D "$w"; done', id="builtin-read"),
        pytest.param('w=clean; LC_ALL=C printf -v w %s protected; git branch -D "$w"', id="prefixed-printf-v"),
    ])
    def test_an_assigning_builtin_is_known_by_its_real_name(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert "refs/heads/clean" not in refs and undetermined, (refs, undetermined)

    def test_s5_knows_a_prefixed_read(self, tmp_path):
        cmd = f'W={tmp_path}; IFS= read -r W <<< /elsewhere; git -C "$W" commit -m x'
        assert commit_targets(cmd, "/base")[0]["unresolved"]

    def test_a_prefixed_cd_still_moves_the_directory(self, tmp_path):
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, _ = _guard(f'CDPATH= cd "{repo}" && git branch -D topic', tmp_path)
        assert blocked and sha[:7] in err

    def test_a_subshell_after_time_is_read_as_one(self, tmp_path):
        """`time ( ... )` is a timed subshell: its last operand does not carry the `)`."""
        repo = _repo(tmp_path / "main")
        dirty = _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        commands = _commands(f"cd {repo} && time (git worktree remove {dirty})", "/base")
        assert commands[-1].tokens == ["git", "worktree", "remove", str(dirty)]
        blocked, err, _ = _guard(f"cd {repo} && time (git worktree remove {dirty})", tmp_path)
        assert blocked and "未提交" in err, err


# ---------------------------------------------------------------------------
# Review 3 rework: one function per rule, every place through it
# ---------------------------------------------------------------------------


class TestReview3Rework:
    # -- rule 1: the fast path rests on HEAD staying put for the whole line --

    def test_a_detach_earlier_on_the_line_takes_the_fast_path_away(self, tmp_path):
        """`git checkout --detach topic; git branch -d topic`: git deletes it merged into the new, detached HEAD."""
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, _ = _guard("git checkout -q --detach topic; git branch -d topic", repo)
        assert blocked and sha[:7] in err

    @pytest.mark.parametrize("mover", [
        "checkout --detach x", "checkout v1.0", "switch --detach x", "reset --hard x", "rebase main",
        "bisect start", "commit --amend -m x", "worktree add --detach ../w x", "pull --rebase",
    ])
    def test_every_head_mover_is_seen(self, tmp_path, mover):
        plan = plan_teardowns(f"git {mover}; git branch -d topic", tmp_path)
        assert plan.deletions[0][3] is False, plan.deletions

    @pytest.mark.parametrize("other", ["status", "checkout -- README.md", "log -1", "fetch"])
    def test_commands_that_leave_head_alone_keep_it(self, tmp_path, other):
        plan = plan_teardowns(f"git {other}; git branch -d topic", tmp_path)
        assert plan.deletions[0][3] is True, plan.deletions

    # -- rule 2: one way to undo quotes and escapes; only ~ and ~/ expand --

    def test_an_escaped_space_in_a_directory_is_one_word_everywhere(self, tmp_path):
        repo = _repo(tmp_path / "a b" / "main")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        escaped = str(repo).replace(" ", "\\ ")
        assert _commands(f"git >/dev/null -C {escaped} branch -D x", "/b")[0].tokens == [
            "git", "-C", str(repo), "branch", "-D", "x"]
        blocked, err, _ = _guard(f"git >/dev/null -C {escaped} worktree remove --force .worktrees/dirty", tmp_path)
        assert blocked and "未提交" in err, err

    @pytest.mark.parametrize("operand", ["~+/.worktrees/dirty", "~-/x", "~nobody/x"])
    def test_a_tilde_form_other_than_home_cannot_be_read(self, tmp_path, operand):
        _t, _refs, undetermined = _plan(f"git worktree remove {operand}", tmp_path)
        assert undetermined, undetermined

    def test_home_is_still_read(self, tmp_path):
        plan = plan_teardowns("git worktree remove ~/w", tmp_path)
        assert plan.removals == [(str(tmp_path), os.path.expanduser("~/w"))] and not plan.undetermined

    # -- rule 3: one normalization of the command word --

    @pytest.mark.parametrize(("words", "name"), [
        (["then", "time", "-p", "IFS=", "command", "-p", "read", "w"], "read"),
        (["!", "exec", "env", "-i", "-u", "X", "A=1", "nohup", "git", "x"], "git"),
        (["do", "builtin", "cd", "/x"], "cd"),
        (["A=1", "B=2"], ""),
    ])
    def test_the_command_word_past_reserved_words_assignments_and_wrappers(self, words, name):
        assert lx.command_name(words)[0] == name

    @pytest.mark.parametrize("shape", ["then time ({cmd})", "then ({cmd})", "then time -p ({cmd})"])
    def test_a_subshell_after_a_reserved_word_is_read(self, tmp_path, shape):
        repo = _repo(tmp_path / "main")
        dirty = _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        cmd = "if true; " + shape.format(cmd=f"git worktree remove {dirty}") + "; fi"
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "未提交" in err, err

    def test_env_dash_c_is_where_git_runs(self, tmp_path):
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, _ = _guard(f'env -C "{repo}" git branch -D topic', tmp_path)
        assert blocked and sha[:7] in err

    # -- rule 4: only a plain literal is known --

    @pytest.mark.parametrize("cmd", [
        pytest.param('declare -i W=1+1; git branch -D "$W"', id="declare-i"),
        pytest.param('declare W=main; git branch -D "$W"', id="declare-plain"),
        pytest.param('typeset W=main; git branch -D "$W"', id="typeset"),
        pytest.param('export -n W=main; git branch -D "$W"', id="export-option"),
        pytest.param('readonly -a W=main; git branch -D "$W"', id="readonly-option"),
        pytest.param('command declare -i W=1+1; git branch -D "$W"', id="wrapped-declare"),
        pytest.param('declare -i W; W=1+1; git branch -D "$W"', id="attribute-then-assign"),
        pytest.param('W=main; ((W=1+1)); git branch -D "$W"', id="arithmetic-command"),
    ])
    def test_a_value_the_shell_may_compute_is_not_a_literal(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert not refs and undetermined, (refs, undetermined)

    @pytest.mark.parametrize("cmd", [
        'W=main; git branch -D "$W"', 'export W=main; git branch -D "$W"', 'command export W=main; git branch -D "$W"',
    ])
    def test_a_plain_literal_is_known(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert refs == ["refs/heads/main"] and not undetermined, (refs, undetermined)

    def test_with_continue_in_the_body_its_assignments_are_unknown_in_the_loop(self, tmp_path):
        """A conditional continue may skip the assignment that puts T back: round two sees the dirty one."""
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/clean", "clean")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        cmd = ('T=.worktrees/clean; for w in a b; do git worktree remove "$T"; T=.worktrees/dirty; '
               '[ -n "$w" ] || continue; T=.worktrees/clean; done')
        blocked, err, _ = _guard(cmd, repo)
        assert blocked, err


# ---------------------------------------------------------------------------
# Review 4 rework: the last places a rule had not reached
# ---------------------------------------------------------------------------


class TestReview4Rework:
    # -- rule 1: a location that does not exist yet, or that the line creates, cannot be judged --

    def test_a_worktree_created_earlier_on_the_line_cannot_be_judged(self, tmp_path):
        """`git worktree add --detach X topic && git -C X branch -d topic`: X is not there when the guard looks."""
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        fresh = tmp_path / "fresh"
        blocked, err, _ = _guard(f'git worktree add --detach "{fresh}" topic && git -C "{fresh}" branch -d topic', repo)
        assert blocked and "不存在" in err, err

    def test_an_existing_directory_the_line_turns_into_a_worktree_cannot_be_judged(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        empty = tmp_path / "empty"
        empty.mkdir()
        blocked, err, _ = _guard(f'git worktree add --detach "{empty}" topic; git -C "{empty}" branch -d topic', repo)
        assert blocked and "新建" in err, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("git -C {missing} branch -D topic", id="dash-C"),
        pytest.param("mkdir -p {missing} && git -C {missing} branch -d topic", id="mkdir-then-dash-C"),
        pytest.param("env -C {missing} git branch -D topic", id="env-C"),
    ])
    def test_a_missing_location_is_not_read_as_no_repository(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd.format(missing=tmp_path / "missing"), tmp_path)
        assert not refs and undetermined, (refs, undetermined)

    # -- rule 2: submodule update detaches the submodules' HEADs --

    def test_submodule_update_takes_the_fast_path_away_inside_submodules_only(self, tmp_path):
        (tmp_path / "sub").mkdir()
        inside = plan_teardowns(f"git submodule update --init; git -C {tmp_path}/sub branch -d x", tmp_path)
        here = plan_teardowns("git submodule update --init; git branch -d x", tmp_path)
        assert inside.deletions[0][3] is False and here.deletions[0][3] is True

    # -- rule 3: a directory-changing wrapper moves every command, rm included --

    def test_env_dash_c_moves_rm_too(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _worktree(repo, ".worktrees/dirty", "dirty", dirty=True)
        blocked, err, _ = _guard(f'env -C "{repo}" rm -rf .worktrees/dirty', tmp_path)
        assert blocked and "未提交" in err, err

    # -- rule 4: arithmetic assigns too --

    @pytest.mark.parametrize("cmd", [
        pytest.param('N=clean; if ((N++)); then :; fi; git branch -D "$N"', id="if-postincrement"),
        pytest.param('N=clean; while ((--N)); do :; done; git branch -D "$N"', id="while-predecrement"),
        pytest.param('N=clean; (( N += 1 )); git branch -D "$N"', id="spaced-compound-assignment"),
        pytest.param('N=clean; let N=N+1; git branch -D "$N"', id="let"),
        pytest.param('N=clean; let "N <<= 1"; git branch -D "$N"', id="let-shift-assign"),
    ])
    def test_an_arithmetic_assignment_makes_its_variable_unknown(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert "refs/heads/clean" not in refs and undetermined, (refs, undetermined)

    def test_an_arithmetic_comparison_assigns_nothing(self, tmp_path):
        _t, refs, undetermined = _plan('N=main; M=1; ((M >= 1 && M != 2)); git branch -D "$N"', tmp_path)
        assert refs == ["refs/heads/main"] and not undetermined, (refs, undetermined)


# ---------------------------------------------------------------------------
# Review 5 rework
# ---------------------------------------------------------------------------


class _SlowPath:
    """os.path whose disk calls each take `cost` seconds of a fake clock."""

    def __init__(self, clock, cost):
        self._clock, self._cost = clock, cost

    def __getattr__(self, name):
        real = getattr(os.path, name)
        if name in ("isdir", "isfile", "exists", "islink", "realpath", "lexists"):
            def slow(*args, **kwargs):
                self._clock[0] += self._cost
                return real(*args, **kwargs)
            return slow
        return real


class _SlowOs:
    def __init__(self, clock, cost):
        self.path = _SlowPath(clock, cost)
        self._clock, self._cost = clock, cost

    def __getattr__(self, name):
        real = getattr(os, name)
        if name in ("scandir", "listdir", "lstat", "readlink"):
            def slow(*args, **kwargs):
                self._clock[0] += self._cost
                return real(*args, **kwargs)
            return slow
        return real


class _FakeTime:
    def __init__(self, clock):
        self._clock = clock

    def monotonic(self):
        return self._clock[0]

    def __getattr__(self, name):
        return getattr(time, name)


class TestReview5Rework:
    # -- rule 1: a directory written as a variable cannot be judged; $PWD only where the line knows it --

    def test_env_dash_c_to_pwd_reads_the_known_directory(self, tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, "wt", "wt", dirty=True)
        blocked, err, _ = _guard('env -C "$PWD" rm -rf wt', repo)
        assert blocked and "未提交" in err and str(wt) in err, err

    @pytest.mark.parametrize("cmd", [
        pytest.param('env -C "$X" rm -rf wt', id="env-C-variable"),
        pytest.param('cd "$X" && env -C "$PWD" rm -rf wt', id="pwd-after-an-unknown-cd"),
    ])
    def test_a_variable_directory_cannot_be_judged(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        _worktree(repo, "wt", "wt", dirty=True)
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "运行时才确定" in err, err

    # -- rule 2: one budget for every disk read and every git process --

    def test_a_slow_mount_is_cut_at_the_deadline_with_where_it_was(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path / "main")
        (repo / ".gitignore").write_text("data/\n")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-q", "-m", "ignore")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        for i in range(40):
            _fill(wt / "data" / f"d{i}", "a", "b")
        clock = [0.0]
        for module in (look, teardown_guard):
            monkeypatch.setattr(module, "os", _SlowOs(clock, 0.05))
        for module in (look, judge):
            monkeypatch.setattr(module, "time", _FakeTime(clock))
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo, Limit(host_s=5, answer_s=3.5))
        assert blocked and "超时" in err and "卡在" in err, err
        assert clock[0] <= 3.5 + 0.1, clock[0]

    # -- rule 3: a git command's own options come before its action word --

    @pytest.mark.parametrize("mover", ["submodule -q update", "submodule --quiet update --init",
                                       "submodule -q foreach x"])
    def test_options_before_the_action_word_are_skipped(self, tmp_path, mover):
        (tmp_path / "sub").mkdir()
        plan = plan_teardowns(f"git {mover}; git -C {tmp_path}/sub branch -d x", tmp_path)
        assert plan.deletions[0][3] is False, plan.deletions

    def test_git_subcommand_reads_the_action_word(self):
        assert lx.git_subcommand(["submodule", "-q", "update", "--init"]) == ("submodule", "update", ["--init"])
        assert lx.git_subcommand(["worktree", "remove", "--force", "x"]) == ("worktree", "remove", ["--force", "x"])

    # -- rule 4: a C-style for loop is not unrolled, and what its header assigns is unknown --

    @pytest.mark.parametrize("cmd", [
        pytest.param('i=main; for ((i=0; i<3; i++)); do git branch -D "b$i"; done', id="in-the-body"),
        pytest.param('i=main; for ((i=0; i<3; i++)); do :; done; git branch -D "$i"', id="after-the-loop"),
        pytest.param('i=main; for (( i = 0 ; i < 3 ; i++ )); do git branch -D "$i"; done', id="spaced"),
    ])
    def test_a_c_style_loop_variable_is_unknown(self, tmp_path, cmd):
        _t, refs, undetermined = _plan(cmd, tmp_path)
        assert not refs and undetermined, (refs, undetermined)


# ---------------------------------------------------------------------------
# `((`: an arithmetic command only where bash reads one (checked against bash 5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("cmd", "parts"), [
    pytest.param("for((i=0;i<3;i++))", ["for((i=0;i<3;i++))"], id="c-style-for-header"),
    pytest.param("echo((1))", ["echo((1))"], id="after-a-command-word"),
    pytest.param("if((x))", ["if", "((x))"], id="glued-to-a-reserved-word"),
    pytest.param("time -p ((x))", ["time -p", "((x))"], id="after-time-and-its-option"),
    pytest.param("A=1 ((x))", ["A=1", "x"], id="after-an-assignment"),
    pytest.param("env((x))", ["env((x))"], id="glued-to-an-executor"),
    pytest.param("time -p -- ((x))", ["time -p --", "((x))"], id="after-time-its-option-and-double-dash"),
    pytest.param("coproc ((x))", ["coproc", "x"], id="after-coproc-in-a-subshell-of-its-own"),
])
def test_double_parentheses_make_an_arithmetic_command_only_where_bash_reads_one(cmd, parts):
    """At the start of a command, or right after a reserved word a command may follow in this shell (`if`,
    `while`, `until`, `elif`, `then`, `else`, `do`, `!`, `{`, `time` with `-p` and `--`), `((` opens an
    arithmetic command, `for((` a C-style loop header; after any other word bash reports a syntax error, so it is
    read as no command, however short or long that word (`echo((1))`, `A=1 ((x))`). coproc hands what follows to
    a subshell of its own (an executor, design §3.5 table three): its `((` is read as that subshell's brackets."""
    assert [text for kind, text, _before, _after in lx.parts_of(cmd) if kind == "cmd"] == parts


@pytest.mark.parametrize(("cmd", "branch"), [
    pytest.param("N=7; time -p -- ((N=42)); git branch -D topic-$N", None, id="time-assigns-here"),
    pytest.param("N=7; coproc ((N=42)); git branch -D topic-$N", "refs/heads/topic-7", id="coproc-assigns-elsewhere"),
    pytest.param("N=7; coproc((N=42)); git branch -D topic-$N", "refs/heads/topic-7", id="coproc-glued"),
    pytest.param("N=7; coproc (( N=42 )); git branch -D topic-$N", "refs/heads/topic-7", id="coproc-spaced"),
    pytest.param("N=7; coproc ((\nN=42\n)); git branch -D topic-$N", "refs/heads/topic-7", id="coproc-over-lines"),
])
def test_an_arithmetic_command_assigns_where_it_runs(tmp_path, cmd, branch):
    """bash 5: `time -p -- ((N=42))` sets N here, so the branch is no longer topic-7 (cannot tell, blocks);
    `coproc ((N=42))` sets it in the coprocess, however written (the lines of its body are no commands of this
    shell: the fifth review's three-line form once had topic-42 checked), so topic-7 is still the one deleted."""
    _t, refs, undetermined = _plan(cmd, tmp_path)
    if branch is None:
        assert not refs and undetermined, (refs, undetermined)
    else:
        assert refs == [branch] and not undetermined, (refs, undetermined)


# ---------------------------------------------------------------------------
# A huge line: read in linear time, bounded by the deadline and a length cap
# ---------------------------------------------------------------------------


class TestHugeLines:
    def test_a_line_over_the_cap_with_a_teardown_word_is_blocked_at_once(self, tmp_path):
        repo = _repo(tmp_path / "main")
        cmd = "W" + "a" * (lx.MAX_LINE + 1) + "=1; git branch -D x"
        started = time.perf_counter()
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "超过" in err and str(lx.MAX_LINE) in err, err[:200]
        assert time.perf_counter() - started < 2.0

    def test_a_huge_line_without_teardown_words_passes_unread(self, tmp_path):
        def run(size: int) -> None:
            blocked, err, _ = _guard("echo " + "a(" * size, tmp_path)
            assert not blocked, err[:200]

        assert_linear(run, 200_000)

    def test_a_line_full_of_parentheses_is_read_in_linear_time(self, tmp_path):
        """20,000 ` (` under the cap: the reader once looked back over the command at each one (about
        4.5 s on the development machine) and needed the deadline; now each is answered as it is read."""
        repo = _repo(tmp_path / "main")

        def run(size: int) -> None:
            blocked, err, _ = _guard("git branch -D no-such-branch; echo " + "a (" * size, repo)
            assert not blocked, err[:200]

        assert_linear(run, 20_000)

    def test_a_long_real_line_is_read_in_linear_time(self, tmp_path):
        repo = _repo(tmp_path / "main")

        def run(size: int) -> None:
            blocked, err, _ = _guard("W" + "a" * size + "=1; git branch -D no-such-branch", repo)
            assert not blocked, err[:200]

        assert_linear(run, 60_000)

    def test_names_fed_to_an_executor_are_looked_up_once_each(self, tmp_path):
        """The fifth review's line: one xargs fed 3,900 references to a name the line assigns 1,450 values. Looked
        up per reference, that was 5.7 million candidates and the plan's deadline; per name, it costs about what a
        plain line as long does."""
        assigned = "".join(f"D=$HOME/v{k:04}abcdefghijklmn; " for k in range(1450))  # 1,450 values of D
        line = assigned + "echo" + " $D" * 3900 + " | xargs rm -rf"
        plain = "rm -rf /no/such/dir; echo " + "a" * (len(line) - 26)

        def took(cmd: str) -> float:
            started = time.perf_counter()
            plan_teardowns(cmd, tmp_path)
            return time.perf_counter() - started

        base = min(took(plain) for _ in range(2))
        assert took(line) < 12 * base + 0.1, (base, len(line))

    # Crafted lines the reader once read in quadratic time (task a13520b9, third review): the word being read
    # joined again at every `(` glued to it, and every command of a pipeline copying the ones before it.
    @pytest.mark.parametrize(("line", "size"), [
        pytest.param(lambda size: "rm -rf /no/such/dir; cat" + "(" * size, 20_000, id="parentheses-glued-to-a-word"),
        pytest.param(lambda size: "rm -rf /no/such/dir; cat 💡<<EOF" + "(" * size + "\n" + "💡" * size + "\nEOF\n",
                     12_000, id="parentheses-after-a-heredoc"),
        pytest.param(lambda size: "echo|" * size + "xargs rm -rf /no/such/dir", 8_000, id="long-pipeline-into-xargs"),
        pytest.param(lambda size: "A=x; " + "$A" * size + " rm -rf /no/such/dir", 20_000,
                     id="known-references-before-the-command-word"),
        pytest.param(lambda size: "D=$HOME/no-such; " + 'ls "$D" | xargs rm -rf; ' * size, 320,
                     id="many-xargs-fed-by-a-name"),  # the line once read again for each (fourth review)
    ])
    def test_a_crafted_line_is_read_in_linear_time(self, tmp_path, line, size):
        def run(size: int) -> None:
            blocked, err, _ = _guard(line(size), tmp_path)
            assert not blocked, err[:200]

        assert_linear(run, size)


# ---------------------------------------------------------------------------
# Final review rework: one reading of where a cd leaves the shell (_cd_destination)
# ---------------------------------------------------------------------------


def _dirty_worktree_at(place, repo_name: str = "repo"):
    """A repository under `place` with a dirty linked worktree `place/wt`."""
    repo = _repo(place / repo_name)
    _git(repo, "worktree", "add", "-q", str(place / "wt"), "-b", "wt")
    (place / "wt" / "scratch.txt").write_text("never committed\n")
    return repo


class TestWhereACdLeavesTheShell:
    """S4 and S5 read every cd the same way, so both judge what runs after it where it runs."""

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        _dirty_worktree_at(home)
        monkeypatch.setenv("HOME", str(home))
        (tmp_path / "elsewhere").mkdir()
        return home

    @pytest.mark.parametrize("cmd", [
        pytest.param("cd && rm -rf wt", id="rm"),
        pytest.param('cd; git -C "$PWD/repo" worktree remove --force "$PWD/wt"', id="pwd-follows"),
        pytest.param("cd -- && rm -rf wt", id="dashdash"),
    ])
    def test_a_bare_cd_goes_home(self, tmp_path, home, cmd):
        blocked, err, _ = _guard(cmd, tmp_path / "elsewhere")
        assert blocked and "未提交" in err and str(home / "wt") in err, err

    def test_s5_takes_a_bare_cd_home(self, tmp_path, home):
        assert [c["cwd"] for c in commit_targets("cd && git commit -m x", str(tmp_path))] == [str(home)]

    @pytest.mark.parametrize("wrapper", ["env", "env -i", "nohup", "exec"])
    def test_cd_run_as_an_external_program_leaves_the_shell_where_it_is(self, tmp_path, home, wrapper):
        """macOS has /usr/bin/cd: `env cd x` runs it in a child and the shell never moves."""
        blocked, err, _ = _guard(f"{wrapper} cd {tmp_path / 'elsewhere'}; rm -rf wt", home)
        assert blocked and "未提交" in err, err
        targets = commit_targets(f"{wrapper} cd {tmp_path / 'elsewhere'}; git commit -m x", str(home))
        assert targets == [{"cwd": str(home), "unresolved": "", "after_switch": False}]

    @pytest.mark.parametrize("wrapper", ["command", "command -p", "builtin", "time"])
    def test_command_and_builtin_cd_move_the_shell(self, tmp_path, home, wrapper):
        blocked, err, _ = _guard(f"{wrapper} cd {home} && rm -rf wt", tmp_path / "elsewhere")
        assert blocked and "未提交" in err, err

    def test_command_v_only_names_cd(self, tmp_path, monkeypatch):
        """`command -v cd` says what cd is and moves nothing: it is no bare cd."""
        _dirty_worktree_at(tmp_path / "here")
        monkeypatch.setenv("HOME", str(tmp_path / "away"))
        blocked, err, _ = _guard("command -v cd; rm -rf wt", tmp_path / "here")
        assert blocked and "未提交" in err, err

    @pytest.mark.parametrize(("cmd", "names"), [
        pytest.param("cd -; rm -rf wt", "OLDPWD", id="previous-directory"),
        pytest.param('cd "$X"; rm -rf wt', "X 这一行里没有给它赋值", id="unknown-variable"),
        pytest.param('X=$(pwd); cd "$X"; X=/elsewhere; rm -rf wt', "X 赋的值含变量", id="reason-as-it-stood-at-the-cd"),
        pytest.param("cd ~nobody; rm -rf wt", "~nobody", id="another-users-home"),
    ])
    def test_a_cd_to_a_value_the_line_does_not_know_leaves_the_place_unknown(self, tmp_path, cmd, names):
        _dirty_worktree_at(tmp_path)
        blocked, err, _ = _guard(cmd, tmp_path)
        assert blocked and "运行时才确定" in err and names in err, err

    # A value the line knows is the literal it holds (Leader's ruling on the final review): the
    # verdict is the one the literal gets, whatever operator follows the cd.
    @pytest.mark.parametrize("shape", [
        pytest.param("cd {to} && rm -rf wt", id="rm-after-and"),
        pytest.param("cd {to}; rm -rf wt", id="rm-after-semicolon"),
        pytest.param("cd {to} && git worktree remove --force wt", id="worktree-remove"),
        pytest.param("cd {to} && git branch -D wt", id="branch-delete"),
        pytest.param("cd {to}; rm -rf __pycache__", id="cache-cleanup"),
    ])
    @pytest.mark.parametrize("to", ["sub", "sub/..", "missing", "../base/sub"])
    def test_a_known_value_is_judged_as_the_literal_it_holds(self, tmp_path, shape, to):
        base = tmp_path / "base"
        _dirty_worktree_at(base / "sub")
        (base / "sub" / "__pycache__").mkdir()
        def verdict(cmd):
            blocked, err, _ = _guard(cmd, base)
            return blocked, err[err.find("[OS BLOCK]"):]  # one process writes one document: later diagnostics differ

        literal = verdict(shape.format(to=to))
        assert verdict(f"V={to}; " + shape.format(to='"$V"')) == literal
        assert verdict(f"for V in x {to}; do :; done; " + shape.format(to="$V")) == literal

    def test_cd_to_a_known_value_and_then_cleaning_a_cache_passes(self, tmp_path):
        """The replay's three: `Q=../…; V=$Q/v; … cd $V && rm -rf __pycache__` cleaning a cache."""
        (tmp_path / "artifacts" / "v" / "__pycache__").mkdir(parents=True)
        (tmp_path / "work").mkdir()
        blocked, err, _ = _guard("Q=../artifacts; V=$Q/v; cd $V && rm -rf __pycache__", tmp_path / "work")
        assert not blocked, err

    def test_after_and_a_known_value_is_where_the_chain_runs(self, tmp_path):
        base = tmp_path / "base"
        _dirty_worktree_at(base / "sub")
        blocked, err, _ = _guard('V=sub; cd "$V" && rm -rf wt', base)
        assert blocked and "未提交" in err and str(base / "sub" / "wt") in err, err
        assert commit_targets('V=sub; cd "$V" && git commit -m x', str(base))[0]["cwd"] == str(base / "sub")

    def test_a_known_value_that_is_not_there_cannot_place_a_git_command(self, tmp_path):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard('V=missing; cd "$V" && git branch -D wt', repo)
        assert blocked and "在评估时还不存在" in err, err

    @pytest.mark.parametrize(("cmd", "token"), [
        pytest.param("cd -; git commit -m x", "$OLDPWD", id="previous-directory"),
        pytest.param('cd "$X"; git commit -m x', "$X", id="unknown-variable"),
        pytest.param('printf -v PWD /x; git -C "$PWD" commit -m x', "$PWD", id="pwd-rebound"),
    ])
    def test_s5_still_blocks_where_the_place_is_unknown(self, tmp_path, cmd, token):
        repo = _repo(tmp_path / "main")
        assert [c["unresolved"] for c in commit_targets(cmd, str(repo))] == [token]
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "目标仓库判不出" in err, err

    @pytest.mark.parametrize("cmd", [
        pytest.param('W={home}; cd "$W" && rm -rf wt', id="absolute-variable"),
        pytest.param("cd {home} && rm -rf wt", id="absolute-literal"),
        pytest.param("cd {home}/repo && cd .. && rm -rf wt", id="relative-literal"),
        pytest.param('cd ~ && rm -rf "$PWD/wt"', id="tilde"),
    ])
    def test_a_literal_place_is_still_read(self, tmp_path, home, cmd):
        blocked, err, _ = _guard(cmd.format(home=home), tmp_path / "elsewhere")
        assert blocked and "未提交" in err and "运行时才确定" not in err, err


_SEPARATORS = [pytest.param("; ", id="semicolon"), pytest.param("\n", id="newline")]


class TestAPlaceThatCannotBeJudged:
    """Where a git command runs, read once (_place_of) for S4 and S5 (Leader's rulings).

    A place that is not there when the guard looks cannot be judged: a cd to it fails,
    and what follows `;` or a newline runs where the shell already was. S5 blocks that
    as "目标仓库判不出"; only a timeout stays an advisory (ruling D4, task 3adfedf9).
    A place the line itself makes and reaches only through && (a failed cd ends the
    chain) holds nobody's claim, so S5 lets the commit through; S4 still cannot judge it.
    A place that is there is judged as it stands, whatever the line does to it first.
    """

    @pytest.mark.parametrize("sep", _SEPARATORS)
    @pytest.mark.parametrize("cd", [
        pytest.param("cd missing", id="literal"),
        pytest.param("cd {repo}/missing", id="absolute-literal"),
        pytest.param('W=missing; cd "$W"', id="known-value"),
        pytest.param("for W in missing; do :; done; cd $W", id="literal-loop"),
    ])
    def test_s5_blocks_a_commit_after_a_cd_that_will_fail(self, tmp_path, cd, sep):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cd.format(repo=repo) + sep + "git commit -m x", repo)
        assert blocked and "目标仓库判不出" in err and "在评估时还不存在" in err, err

    @pytest.mark.parametrize("sep", _SEPARATORS)
    def test_s5_blocks_a_commit_through_dash_c_to_a_missing_directory(self, tmp_path, sep):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(f"git status{sep}git -C missing commit -m x", repo)
        assert blocked and "目标仓库判不出" in err, err

    @pytest.mark.parametrize("sep", _SEPARATORS)
    @pytest.mark.parametrize("make", [
        pytest.param("git init -q fresh{sep}cd fresh", id="git-init"),
        pytest.param("mkdir fresh{sep}cd fresh{sep}git init -q", id="mkdir"),
        pytest.param('W=fresh; git init -q "$W"{sep}cd "$W"', id="known-value"),
    ])
    def test_s5_blocks_a_commit_in_a_directory_the_line_creates(self, tmp_path, make, sep):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(make.format(sep=sep) + sep + "git commit -m x", repo)
        assert blocked and "目标仓库判不出" in err, err

    @pytest.mark.parametrize("make", [
        pytest.param("mkdir fresh && cd fresh && git init -q && ", id="mkdir"),
        pytest.param("git init -q fresh && cd fresh && ", id="git-init"),
        pytest.param('W=fresh; mkdir "$W" && cd "$W" && git init -q && ', id="known-value"),
        pytest.param("mkdir fresh; cd fresh && git init -q && ", id="cd-heads-the-chain"),
        pytest.param("mkdir fresh && git -C fresh init -q && git -C ", id="dash-c"),
    ])
    def test_s5_lets_through_a_commit_in_a_repository_the_chain_initializes(self, tmp_path, make):
        """`git init` there earlier in the same && chain: the commit lands in a repository nobody can have claimed."""
        repo = _repo(tmp_path / "main")
        cmd = make + ("fresh commit -m x" if make.endswith("-C ") else "git commit -m x")
        assert commit_targets(cmd, str(repo)) == []
        blocked, err, _ = _guard(cmd, repo)
        assert not blocked, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("mkdir fresh && cd fresh; git commit -m x", id="chain-ends-before-the-commit"),
        pytest.param("mkdir fresh && cd fresh\ngit init -q && git commit -m x", id="newline-before-the-commit"),
    ])
    def test_s5_blocks_a_made_place_a_failed_cd_would_swap_for_the_old_one(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and "目标仓库判不出" in err, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("mkdir -p there && cd there && git init -q && git commit -m x", id="and"),
        pytest.param("mkdir -p there; cd there; git commit -m x", id="semicolon"),
        pytest.param("git init -q there; cd there; git commit -m x", id="git-init"),
    ])
    def test_s5_judges_a_place_that_is_there_as_it_stands(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        (repo / "there").mkdir()
        assert [c["cwd"] for c in commit_targets(cmd, str(repo))] == [str(repo / "there")]
        blocked, err, _ = _guard(cmd, repo)
        assert not blocked, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("mkdir fresh && cd fresh && git branch -D topic", id="made-and-reached-through-and"),
        pytest.param("git init -q there; cd there; git branch -D topic", id="there-and-made-anew"),
    ])
    def test_s4_still_cannot_judge_a_place_the_line_makes(self, tmp_path, cmd):
        repo = _repo(tmp_path / "main")
        (repo / "there").mkdir()
        blocked, err, _ = _guard(cmd, repo)
        assert blocked and ("在评估时还不存在" in err or "由本行前面的命令新建" in err), err

    @pytest.mark.parametrize("sep", _SEPARATORS)
    @pytest.mark.parametrize("cd", [pytest.param("cd missing", id="literal"),
                                    pytest.param('W=missing; cd "$W"', id="known-value")])
    def test_s4_cannot_place_a_branch_deletion_after_a_cd_that_will_fail(self, tmp_path, cd, sep):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cd + sep + "git branch -D topic", repo)
        assert blocked and "在评估时还不存在" in err, err

    @pytest.mark.parametrize("sep", _SEPARATORS)
    def test_copying_files_into_the_place_does_not_create_it(self, tmp_path, sep):
        """`cp a b .` puts files into a directory that is there: the commit after it is judged as usual."""
        repo = _repo(tmp_path / "main")
        (tmp_path / "a.txt").write_text("a\n")
        blocked, err, _ = _guard(f"cp {tmp_path}/a.txt .{sep}git add a.txt{sep}git commit -m x", repo)
        assert not blocked, err

    def test_copying_into_a_directory_creates_the_entry_inside_it(self, tmp_path):
        repo = _repo(tmp_path / "main")
        (repo / "tmpl").mkdir()
        (repo / "there" / "tmpl").mkdir(parents=True)
        blocked, err, _ = _guard("cp -r tmpl there; git -C there/tmpl branch -D topic", repo)
        assert blocked and "由本行前面的命令新建" in err, err

    @pytest.mark.parametrize("cmd", [
        pytest.param("mkdir sub && cd sub && git commit -m x", id="cd"),
        pytest.param("mkdir sub && git -C sub commit -m x", id="dash-c"),
        pytest.param("mkdir -p a/b && cd a/b && git commit -m x", id="deeper"),
    ])
    def test_s5_judges_a_new_place_by_the_repository_above_it(self, tmp_path, cmd):
        """git looks for the repository from the closest directory that is there: the commit lands in it."""
        repo = _repo(tmp_path / "main")
        assert [(c["cwd"], c["unresolved"]) for c in commit_targets(cmd, str(repo))] == [(str(repo), "")]

    @pytest.mark.parametrize("sep", _SEPARATORS)
    @pytest.mark.parametrize("cmd", [
        pytest.param("cd missing{sep}cd ..{sep}git commit -m x", id="cd-dotdot"),
        pytest.param("cd missing{sep}git -C .. commit -m x", id="dash-c-dotdot"),
        pytest.param("cd missing{sep}cd ../main{sep}git commit -m x", id="back-where-it-was"),
    ])
    def test_s5_once_a_cd_fails_every_place_after_it_is_unknown(self, tmp_path, cmd, sep):
        """`cd missing; cd ..` lands above where the shell was, not back in it."""
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(cmd.format(sep=sep), repo)
        assert blocked and "目标仓库判不出" in err and "cd 到那里会失败" in err, err

    @pytest.mark.parametrize("sep", _SEPARATORS)
    def test_s4_once_a_cd_fails_every_place_after_it_is_unknown(self, tmp_path, sep):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(f"cd missing{sep}cd ..{sep}git -C main branch -D topic", repo)
        assert blocked and "cd 到那里会失败" in err, err

    def test_an_absolute_cd_after_a_failed_one_is_where_the_shell_is(self, tmp_path):
        repo = _repo(tmp_path / "main")
        blocked, err, _ = _guard(f"cd missing; cd {repo}; git commit -m x", repo)
        assert not blocked, err

    @pytest.mark.parametrize(("cmd", "due"), [
        pytest.param('git commit -m "drop the branch, rm the worktree"', ("S5",), id="words-in-a-message"),
        pytest.param("git branch -D topic && git commit -m x", ("S4", "S5"), id="both"),
        pytest.param('echo "git commit" > note.txt', (), id="quoted-command"),
        pytest.param("ls -la", (), id="neither"),
    ])
    def test_the_guards_due_are_read_from_command_words(self, cmd, due):
        assert tuple(lx.guards_due(cmd)) == due

    def test_a_commit_where_the_place_is_there_is_still_judged(self, tmp_path):
        repo = _repo(tmp_path / "main")
        (repo / "sub").mkdir()
        blocked, err, _ = _guard("cd sub; git commit -m x", repo)
        assert not blocked, err


# ---------------------------------------------------------------------------
# The place model (design §3.5): one case per sample row, for S4 and for S5
# ---------------------------------------------------------------------------

_DESIGN = os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3, "docs",
                       "worktree-teardown-guard-design.md")


def _place_table() -> list:
    """The sample rows of design §3.5 (operators O, effects E, the default D, executors X, word splitting W,
    heredocs H) as pytest params: (command template, S4's conclusion, S5's)."""
    return [pytest.param(command, s4, s5, id=number) for number, _form, command, s4, s5 in _sample_rows()]


def _design_rows(prefixes: str) -> list[list[str]]:
    """The cells of each sample row of design §3.5 whose number starts with one of `prefixes`, the command
    template (the cell in backquotes) written out: ⏎ a newline, ⇥ a tab, ‵ a backquote."""
    with open(_DESIGN, encoding="utf-8") as f:
        text = f.read()
    section = text[text.index("### 3.5 执行位置"):text.index("## 4. 评估")]
    rows = []
    for line in section.splitlines():
        if not re.match(rf"\| [{prefixes}]\d+ \|", line):
            continue
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)[1:-1]]
        at = len(cells) - 3  # the command, before S4's and S5's conclusions
        cells[at] = cells[at].strip("`").replace("⏎", "\n").replace("⇥", "\t").replace("‵", "`")
        rows.append(cells)
    return rows


def _sample_rows() -> list[tuple[str, str, str, str, str]]:
    """(number, form, command template, S4's conclusion, S5's) of each sample row of design §3.5."""
    return [tuple(cells) for cells in _design_rows("OEDXWH")]


def _reading_rows() -> list[tuple[str, str, str, str, str]]:
    """(number, reading, command template, S4's conclusion, S5's) of the two-readings samples of design §3.5."""
    return [(number, reading, command, s4, s5) for number, reading, _form, command, s4, s5 in _design_rows("R")]


@pytest.fixture(scope="class")
def place_layout(tmp_path_factory):
    """The table's layout: {repo} with topic holding the only copy of a commit, `sub`, and {plain}."""
    base = tmp_path_factory.mktemp("places")
    repo = _repo(base / "main")
    _orphan_branch(repo, "topic")
    (repo / "sub").mkdir()
    (base / "plain").mkdir()
    return repo, base / "plain", _git(repo, "rev-parse", "--show-toplevel")


_S4_ARGS, _S5_ARGS = "branch -D topic", "commit -m x"


class TestPlaceTable:
    """Every sample row of the place model, as S4 and as S5 read it."""

    @staticmethod
    def _run(layout, monkeypatch, tmp_path, template: str, args: str):
        """The row's command with `args`, read by the guard of that column alone: on a line both read (a shell line
        neither can read), S4 answers first, and S5's own conclusion is the row's other column."""
        repo, plain, toplevel = layout
        if args == _S4_ARGS:
            monkeypatch.setattr(commit_guard, "check", lambda *_args: ([], []))
        else:
            monkeypatch.setattr(teardowns, "check", lambda *_args: [])
        monkeypatch.setenv("HOME", str(plain))
        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
        claim = {"branch": "master", "ts": time.time() - 7200, "host": None, "agent": ""}
        (data / "branch-claims.json").write_text(json.dumps({"claims": {toplevel: {"agent-OTHER": claim}}}))
        cmd = template.replace("{repo}", str(repo)).replace("{plain}", str(plain)).replace("ARGS", args)
        return _guard(cmd, repo)

    @pytest.mark.parametrize(("template", "s4", "_s5"), _place_table())
    def test_s4(self, place_layout, monkeypatch, tmp_path, template, s4, _s5):
        _assert_s4(self._run(place_layout, monkeypatch, tmp_path, template, _S4_ARGS), s4)

    @pytest.mark.parametrize(("template", "_s4", "s5"), _place_table())
    def test_s5(self, place_layout, monkeypatch, tmp_path, template, _s4, s5):
        _assert_s5(self._run(place_layout, monkeypatch, tmp_path, template, _S5_ARGS), s5)


def _assert_s4(result: tuple[bool, str, list[str]], s4: str) -> None:
    """The guard's answer is the S4 conclusion of design §3.5's samples."""
    blocked, err, _ = result
    if s4 == "评估":
        assert blocked and "只能从这条引用到达" in err, err
    elif s4 == "判不出":
        assert blocked and "运行时才确定" in err, err
    else:
        assert s4 == "放行" and not blocked, err


def _assert_s5(result: tuple[bool, str, list[str]], s5: str) -> None:
    """The guard's answer is the S5 conclusion of design §3.5's samples."""
    blocked, err, warnings = result
    unfinished = any("未能完成，未拦截" in w for w in warnings)
    if s5 == "认领":
        assert blocked and "目标仓库判不出" not in err and "切换了分支" not in err, err
    elif s5 == "判不出":
        assert blocked and "目标仓库判不出" in err, err
    elif s5 == "切换":
        assert blocked and "切换了分支" in err, err
    elif s5 in ("新根", "放行"):
        assert not blocked and not unfinished, (err, warnings)
    else:
        assert s5 == "探测" and not blocked and unfinished, (err, warnings)


# Conclusions from the least strict to the most: a line read two ways ends in the stricter (design §3.5).
_STRICTER = {"S4": ("放行", "评估", "判不出"), "S5": ("放行", "新根", "探测", "认领", "切换", "判不出")}
_DIALECTS = {"bash": lx.BASH, "zsh": lx.ZSH}


def _reading_table() -> list:
    return [pytest.param(command, reading, s4, s5, id=f"{number}-{reading}")
            for number, reading, command, s4, s5 in _reading_rows()]


def _both_readings_table() -> list:
    """Per two-readings sample: the command and the stricter of its two rows' conclusions, S4's and S5's."""
    rows: dict[str, list] = {}
    for number, _reading, command, s4, s5 in _reading_rows():
        rows.setdefault(number, []).append((command, s4, s5))
    params = []
    for number, (bash, zsh) in rows.items():
        assert bash[0] == zsh[0], f"{number}: the two readings of one sample are of one command"
        s4 = max(bash[1], zsh[1], key=_STRICTER["S4"].index)
        s5 = max(bash[2], zsh[2], key=_STRICTER["S5"].index)
        params.append(pytest.param(bash[0], s4, s5, id=number))
    return params


class TestReadingTable:
    """The two-readings samples of design §3.5: each row read the way of its reading alone (the readings narrowed to
    that one), then the line read both ways as the guard does, which ends in the stricter of its two rows."""

    @pytest.mark.parametrize(("template", "reading", "s4", "_s5"), _reading_table())
    def test_s4_in_one_reading(self, place_layout, monkeypatch, tmp_path, template, reading, s4, _s5):
        monkeypatch.setattr(line_walk, "_READINGS", (_DIALECTS[reading],))
        _assert_s4(TestPlaceTable._run(place_layout, monkeypatch, tmp_path, template, _S4_ARGS), s4)

    @pytest.mark.parametrize(("template", "reading", "_s4", "s5"), _reading_table())
    def test_s5_in_one_reading(self, place_layout, monkeypatch, tmp_path, template, reading, _s4, s5):
        monkeypatch.setattr(line_walk, "_READINGS", (_DIALECTS[reading],))
        _assert_s5(TestPlaceTable._run(place_layout, monkeypatch, tmp_path, template, _S5_ARGS), s5)

    @pytest.mark.parametrize(("template", "s4", "_s5"), _both_readings_table())
    def test_s4_both_readings(self, place_layout, monkeypatch, tmp_path, template, s4, _s5):
        _assert_s4(TestPlaceTable._run(place_layout, monkeypatch, tmp_path, template, _S4_ARGS), s4)

    @pytest.mark.parametrize(("template", "_s4", "s5"), _both_readings_table())
    def test_s5_both_readings(self, place_layout, monkeypatch, tmp_path, template, _s4, s5):
        _assert_s5(TestPlaceTable._run(place_layout, monkeypatch, tmp_path, template, _S5_ARGS), s5)

    def test_every_sample_is_read_both_ways(self):
        readings = [(number, reading) for number, reading, *_rest in _reading_rows()]
        numbers = dict.fromkeys(number for number, _reading in readings)
        assert readings == [(number, reading) for number in numbers for reading in ("bash", "zsh")]


class TestExecutorTable:
    """Generated from the executor table itself (design §3.5 table three): every executor in _EXECUTORS has a
    sample row hiding a teardown in the command it hands over (S4 does not let it through) and one with plain
    arguments (S4 lets it through). TestPlaceTable runs those rows."""

    @pytest.mark.parametrize("executor", sorted(lx._EXECUTORS))
    def test_every_executor_has_a_hidden_teardown_and_a_plain_sample(self, executor):
        forms = [(form, s4) for _number, form, _command, s4, _s5 in _sample_rows()
                 if re.match(rf"`{re.escape(executor)}[` ]", form)]
        assert any(s4 != "放行" for _form, s4 in forms), f"{executor}: no sample hides a teardown in it"
        assert any(s4 == "放行" for _form, s4 in forms), f"{executor}: no sample with plain arguments"


class TestOneReading:
    """Which guard reads a line comes from the command positions of the one linear reading (design §3.5),
    the same with the deadline gone: a word handed to another command is no command."""

    @pytest.mark.parametrize(("cmd", "s4", "s5"), [
        pytest.param('git commit -m "fix the branch, rm the worktree"', False, True, id="words-in-a-message"),
        pytest.param('grep "rm" -r .', False, False, id="quoted-pattern"),
        pytest.param("grep -rn branch src", False, False, id="argument"),
        pytest.param("echo git branch -D topic", False, False, id="printed"),
        pytest.param("git branch -D topic", True, False, id="teardown"),
        pytest.param("xargs rm -rf < list", True, False, id="runner"),
        pytest.param("find . -name x -exec rm -rf {} +", True, False, id="find-exec"),
        pytest.param("sudo -u me git worktree remove wt", True, False, id="runner-with-options"),
        pytest.param("$G branch -D topic", True, False, id="runtime-command-word"),
        pytest.param("env A=$H branch -D topic", True, False, id="expansion-before-the-command-word"),
        pytest.param("bash <<'EOF'\ngit branch -D topic\nEOF", True, False, id="heredoc-to-a-shell"),
        pytest.param("cat <<'EOF'\ngit branch -D topic\nEOF", False, False, id="heredoc-to-cat"),
        pytest.param('eval "$(ssh-agent -s)"', False, False, id="script-not-on-the-line"),
        pytest.param("cat x.sh | bash", False, False, id="script-from-a-pipe"),
        pytest.param("git commit -m x && git branch -d topic", True, True, id="both"),
    ])
    def test_the_guards_a_line_is_for(self, cmd, s4, s5):
        due = lx.guards_due(cmd)
        assert ("S4" in due, "S5" in due) == (s4, s5), due

    def test_a_quoted_rm_pattern_in_a_dirty_worktree_tears_nothing_down(self, tmp_path):
        """`grep "rm" -r .` once read as `rm -r .` run in the worktree, and blocked it."""
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, "wt", "wt", dirty=True)
        blocked, err, _ = _guard('grep "rm" -r .', wt)
        assert not blocked, err

    @pytest.mark.parametrize("delimiter", [pytest.param("EOF", id="bare"), pytest.param("'EOF'", id="quoted"),
                                           pytest.param("-EOF", id="dash")])
    def test_a_heredoc_body_is_text_up_to_its_own_delimiter_line(self, tmp_path, delimiter):
        """A heredoc ends at a line holding only its delimiter: not at `EOFX` (a script written with a heredoc of
        its own), nor at a line that merely starts with it. Ending it early once read the rest of the body as
        commands (a replayed file write was blocked on a `SH` line taken for sh reading stdin)."""
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        body = "cat > x <<EOFX\nEOFX\nEOF is not the end\ngit branch -D topic\n"
        blocked, err, _ = _guard(f"cat > t.sh <<{delimiter}\n{body}EOF\nbash t.sh", repo)
        assert not blocked, err

    @pytest.mark.parametrize("chain", [
        pytest.param("sudo " * 5000, id="argv-executors"),
        pytest.param("find . -exec " * 2000, id="nested-find-exec"),
    ])
    def test_an_executor_chain_past_the_limit_is_a_program_of_its_own(self, tmp_path, chain):
        """Past the chain limit the next executor is read as a program of its own, its arguments data, like a script
        the line does not hold (design §3.5, the channels; ruling of 11-30): the guard answers, and lets it through.
        Read one level at a time, it once ran out of Python stack and the guard never answered."""
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        assert "S4" not in lx.guards_due(f"{chain}git branch -D topic")
        blocked, err, _ = _guard(f"{chain}git branch -D topic", repo)
        assert not blocked, err
        assert commit_targets(f"{chain}git commit -m x", str(repo)) == []

    def test_a_here_string_is_no_heredoc(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _orphan_branch(repo, "topic")
        blocked, err, _ = _guard("bash <<<EOF\nEOF\ngit branch -D topic", repo)
        assert blocked and "只能从这条引用到达" in err, err

    def test_with_the_deadline_gone_a_commit_message_does_not_make_the_line_s4s(self, tmp_path):
        repo = _repo(tmp_path / "main")
        blocked, err, warnings = _guard('git commit -m "fix the branch, rm the worktree"', repo, TOO_LATE)
        assert not blocked and any("未能完成，未拦截" in w for w in warnings), (err, warnings)


class TestWordsAndHeredocs:
    """Design §3.5 table four past its sample rows: the two readings, the heredoc reader, and the guards beside
    S4 and S5 that read words through the same lexer."""

    def test_zsh_reads_an_unquoted_value_with_a_space_as_one_path(self, tmp_path):
        """bash splits `$W` into `.../my` and `wt`, neither a worktree; zsh (Claude Code's shell on macOS)
        removes the worktree `my wt`. Read the bash way alone, the dirty worktree went unassessed."""
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/my wt", "mywt", dirty=True)
        blocked, err, _ = _guard(f'W="{wt}"; rm -rf $W', repo)
        assert blocked and "my wt" in err, err

    def test_heredocs_are_read_in_linear_time(self, tmp_path):
        """20,000 heredocs that end and 20,000 that never do, read by the deadline-free pre-scan: each line is
        read once, the line ending a heredoc looked up rather than searched for."""
        def run(size: int) -> None:
            line = "cat <<A\nx\nA\n" * size + "x <<B\n" * size + "git branch -D topic"
            assert dict(lx._due.__wrapped__(line))["S4"]  # read afresh each time: the answer is cached per line

        assert_linear(run, 20_000)

    def test_a_stray_heredoc_mark_is_text(self, tmp_path):
        stray = lx._HEREDOC_MARK + "qnot-hex"
        assert lx._here_document(stray, None) == stray
        blocked, err, _ = _guard(f"bash <<<{stray}", _repo(tmp_path / "main"))
        assert not blocked, err

    def test_s1_reads_the_line_around_a_heredoc_not_its_body(self, tmp_path):
        _, _, quiet = _guard("cat > notes.txt <<'EOF'\nrm -rf *\nEOF", tmp_path)
        _, _, warned = _guard("cat <<'EOF' && rm -rf *\nx\nEOF", tmp_path)
        assert not any("通配符" in w for w in quiet), quiet
        assert any("通配符" in w for w in warned), warned

    def test_s3_reads_a_heredoc_a_shell_runs(self, tmp_path):
        blocked, err, _ = _guard("bash <<'EOF'\ngit add .env\nEOF", _repo(tmp_path / "main"))
        assert blocked and ".env" in err, err


# ---------------------------------------------------------------------------
# Task a13520b9: files holding nothing
# ---------------------------------------------------------------------------


class TestEmptyFiles:
    """A file of no bytes holds no work: it goes with the worktree, listed, without counting."""

    def test_a_worktree_holding_only_empty_files_is_removed_with_them_listed(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, ".env", "data/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / ".env").touch()
        (wt / "data").mkdir()
        (wt / "data" / "cache.db").touch()
        (wt / "notes.txt").touch()
        (wt / "new").mkdir()
        (wt / "new" / "a.txt").touch()
        blocked, err, notes = _guard(f"git worktree remove --force {wt}", repo)
        assert not blocked, err
        for name in (".env", "data/cache.db", "notes.txt", "new/a.txt"):
            assert f"{name}（空文件）" in "\n".join(notes), notes
        assert wt.is_dir()  # read only

    @pytest.mark.parametrize(("name", "says"), [
        pytest.param(".env", "git 完全兜不住", id="ignored"),
        pytest.param("notes.txt", "未提交/未跟踪变更", id="untracked"),
    ])
    def test_one_byte_beside_the_empty_files_still_blocks(self, tmp_path, name, says):
        repo = _repo(tmp_path / "main")
        _ignore(repo, ".env")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "empty.txt").touch()
        (wt / name).write_text("x")
        blocked, err, notes = _guard(f"git worktree remove --force {wt}", repo)
        assert blocked and says in err and name in err, err

    def test_an_empty_file_in_an_ignored_directory_beside_a_real_one(self, tmp_path):
        repo = _repo(tmp_path / "main")
        _ignore(repo, "data/")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        (wt / "data").mkdir()
        (wt / "data" / "empty.csv").touch()
        (wt / "data" / "rows.csv").write_text("only copy\n")
        blocked, err, _ = _guard(f"rm -rf {wt}", repo)
        assert blocked and "data/rows.csv" in err and "data/empty.csv" not in err, err


class TestSecondReview:
    """The second review's two misses: each ran the teardown unassessed."""

    @staticmethod
    def _dirty(tmp_path):
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/dirty", "topic", dirty=True)
        return repo, wt

    @pytest.mark.parametrize("cmd", [
        pytest.param('A=remove; git worktree "$A" .worktrees/dirty', id="action-from-a-variable"),
        pytest.param('A="remove --force"; git worktree $A .worktrees/dirty', id="action-and-option-split-from-one"),
    ])
    def test_a_worktree_removal_whose_action_is_a_variable_is_assessed(self, tmp_path, cmd):
        repo, wt = self._dirty(tmp_path)
        blocked, err, notes = _guard(cmd, repo)
        assert blocked and "未提交/未跟踪变更" in err and "scratch.txt" in err, err
        assert (wt / "scratch.txt").is_file()

    def test_a_branch_deletion_whose_option_is_a_variable_is_assessed(self, tmp_path):
        repo = _repo(tmp_path / "main")
        sha = _orphan_branch(repo, "topic")
        blocked, err, notes = _guard('A=-D; git branch "$A" topic', repo)
        assert blocked and sha[:7] in err and "无法找回" in err, err
        assert _git(repo, "rev-parse", "topic") == sha

    @pytest.mark.parametrize("cmd", [
        pytest.param("printf '%s\\n' .worktrees/dirty | xargs rm -rf", id="xargs"),
        pytest.param("find .worktrees -name dirty -exec rm -rf {} +", id="find-exec"),
        pytest.param('W=$PWD/.worktrees; ls -d "$W"/* | xargs rm -rf', id="assigned-path"),
    ])
    def test_rm_handed_its_targets_from_dot_worktrees_blocks(self, tmp_path, cmd):
        """What hands rm its operands at runtime (xargs' upstream, find's words) is read the way an rm operand is
        (_container_in): `.worktrees` counts there as `.claude/worktrees` does."""
        repo, wt = self._dirty(tmp_path)
        blocked, err, notes = _guard(cmd, repo)
        assert blocked and "交给它的命令提到了 .worktrees" in err, err
        assert (wt / "scratch.txt").is_file()

    @pytest.mark.parametrize(("cmd", "due_a_refusal"), [
        pytest.param("printf '%s\\n' build | xargs rm -rf", False, id="xargs-fed-elsewhere"),
        pytest.param("cd .worktrees/dirty && printf '%s\\n' build | xargs rm -rf", False,
                     id="xargs-fed-elsewhere-on-a-line-naming-dot-worktrees"),
        pytest.param('ls .worktrees; rm -rf "$T"', False, id="runtime-target-on-a-line-naming-dot-worktrees"),
        pytest.param('ls .claude/worktrees; rm -rf "$T"', True, id="runtime-target-on-a-line-naming-claude-worktrees"),
    ])
    def test_the_line_heuristic_stays_as_it_was(self, tmp_path, cmd, due_a_refusal):
        """Only what feeds an executor's rm counts `.worktrees`; a line that merely names it does not, and
        `.claude/worktrees` named anywhere still does (design §3.4, D8: 21 days of real commands with
        `.worktrees` in the line heuristic added 11 blocks, all on scratch directories)."""
        repo, _wt = self._dirty(tmp_path)
        blocked, err, _ = _guard(cmd, repo)
        assert blocked is due_a_refusal, err

    # The third review: what xargs or find puts into rm's words is an operand only known at runtime whatever else
    # rm is given, so what feeds it is read even when its fixed operands can be. The fourth: only what they do
    # put in (xargs adds what it reads, or puts it where its -I string stands; find where `{}` stands).
    @pytest.mark.parametrize("cmd", [
        pytest.param("find .worktrees -print0 | xargs -0 rm -rf -- {scratch}", id="xargs-with-a-fixed-operand"),
        pytest.param("find .worktrees -maxdepth 1 -print0 | xargs -0 -I@ rm -rf @", id="xargs-own-placeholder"),
        # What it lists cannot be read without running it (design §7.2): written as the paths, it passes (below).
        pytest.param("find .worktrees -mindepth 1 -maxdepth 1 -print0 | xargs -0 -I@ rm -rf @/node_modules/.cache",
                     id="xargs-placeholder-into-a-cache-path"),
        # The fifth review: xargs puts its input elsewhere than its one -I string under these (BSD -J appends it
        # without a lone @, -n brings appending back, -i switches to {}); anything but -I and the options that
        # leave its input alone counts as handing rm what it reads.
        pytest.param("find .worktrees -print0 | xargs -0 -J @ rm -rf {scratch}",
                     id="xargs-bsd-J-without-a-lone-placeholder"),
        pytest.param("find .worktrees | xargs -E x -i rm -rf {scratch}", id="xargs-eof-value-then-gnu-i"),
        pytest.param("find .worktrees -print0 | xargs -0 -I@ -n2 rm -rf {scratch}", id="xargs-I-with-n"),
        pytest.param("find .worktrees -print0 | xargs -0 -I@ -i rm -rf {scratch}", id="xargs-I-then-i"),
    ])
    def test_rm_handed_targets_beside_fixed_operands_blocks(self, tmp_path, cmd):
        repo, wt = self._dirty(tmp_path)
        blocked, err, notes = _guard(cmd.format(scratch=tmp_path / "build"), repo)
        assert blocked and "交给它的命令提到了 .worktrees" in err, err
        assert (wt / "scratch.txt").is_file()

    @pytest.mark.parametrize("cluster", ["-eJ", "-iJ", "-lJ"])
    def test_rm_after_a_gnu_option_with_a_joined_value_is_still_read(self, tmp_path, cluster):
        """The sixth review: GNU takes the J of `-eJ`, `-iJ`, `-lJ` as -e's, -i's, -l's own value; read as BSD's
        -J, it swallowed the next word, rm, and S4 never saw the removal."""
        repo, wt = self._dirty(tmp_path)
        blocked, err, notes = _guard(f"xargs {cluster} rm -rf .worktrees/dirty", repo)
        assert blocked and "未提交/未跟踪变更" in err, err
        assert (wt / "scratch.txt").is_file()

    @pytest.mark.parametrize("cmd", [
        pytest.param("printf '%s\\n' build | xargs rm -rf -- {scratch}", id="xargs-fed-elsewhere"),
        pytest.param("find {scratch} -name x -exec rm -rf {{}} +", id="find-elsewhere"),
        pytest.param("find .worktrees -maxdepth 1 -exec rm -rf {scratch} ';'", id="find-without-its-placeholder"),
        pytest.param("find .worktrees -print0 | xargs -0 -I@ rm -rf {scratch}", id="xargs-without-its-placeholder"),
        pytest.param("rm -rf .worktrees/*/node_modules/.cache", id="cache-paths-written-out"),
    ])
    def test_rm_handed_targets_from_elsewhere_passes(self, tmp_path, cmd):
        repo, wt = self._dirty(tmp_path)
        (wt / "node_modules" / ".cache" / "x").mkdir(parents=True)
        blocked, err, notes = _guard(cmd.format(scratch=tmp_path / "build"), repo)
        assert not blocked, err


def _due_rows(guard: str, args: str) -> list:
    """Every sample of design §3.5 (both tables) that `guard` does not let through, written out as it reads it."""
    column = 3 if guard == "S4" else 4  # (number, form or reading, command, S4, S5)
    rows = [(row[0], row[2], row[column]) for row in _sample_rows()]
    rows += [(f"{row[0]}-{row[1]}", row[2], row[column]) for row in _reading_rows()]
    return [pytest.param(command.replace("{repo}", "/srv/main").replace("{plain}", "/srv/plain").replace("ARGS", args),
                         True, id=f"{guard}-{number}") for number, command, said in rows if said != "放行"]


# Lines no guard runs: S4 must not be due (task a13520b9 and the review after it). The first two are the lines
# the session records hold, directories renamed (testlib).
_NOT_TEARDOWNS = [
    pytest.param(BACKGROUND_E2E_LINE, id="e2e-run-in-a-worktree"),
    pytest.param(PATCH_AND_TEST_LINE, id="patch-test-restore-in-a-worktree"),
    pytest.param("grep -R -n -- rm src", id="rm-as-a-grep-pattern"),
    pytest.param("cat <<'EOF'\nrm -rf build\ngit branch -D topic\nEOF", id="quoted-heredoc-cat-prints"),
    pytest.param('IFS= read -r confirm; "$PYTHON" -V', id="prefix-ifs-and-a-runtime-command"),
    pytest.param("rm /tmp/up_cmd.bak", id="one-file"),
    pytest.param("rm -f a.log && ls .worktrees", id="one-forced-file"),
    pytest.param("ls .claude/worktrees/a && git worktree list", id="listing"),
    pytest.param('git commit -m "drop the branch, rm the worktree"', id="words-in-a-message"),
    pytest.param('grep "rm" -r .', id="quoted-pattern"),
    pytest.param("grep -rn branch src", id="argument"),
    pytest.param("echo git branch -D topic", id="printed"),
    pytest.param('git -C "$W" branch --show-current', id="branch-query-in-a-runtime-directory"),
    pytest.param('cp -r "$SRC" /tmp/x', id="recursive-copy"),
    pytest.param('eval "$(ssh-agent -s)"', id="script-not-on-the-line"),
    pytest.param("cat x.sh | bash", id="script-from-a-pipe"),
    # The second review: a runtime word past `--` is an operand, `alias` alone lists, a literal action decides.
    pytest.param('rm -- "$tmp"', id="runtime-operand-past-double-dash"),
    pytest.param("alias | grep branch", id="aliases-listed"),
    pytest.param('git worktree add "$W" -b topic', id="worktree-add-to-a-runtime-directory"),
    pytest.param('git branch -m old -- "$NEW"', id="branch-name-past-double-dash"),
    pytest.param("git branch -a --contains $c | head -5", id="branch-query-with-a-runtime-commit"),
    pytest.param('git update-ref -m "$WHY" refs/heads/topic HEAD', id="update-ref-with-a-runtime-reason"),
]
# Teardowns past design §3.5's samples, each a way of writing one the review found or the walk reads.
_TEARDOWNS = [
    pytest.param("git worktree remove>/tmp/log .worktrees/dirty", id="redirection-glued-to-the-action"),
    pytest.param("git update-ref -d>/dev/null refs/heads/topic", id="redirection-glued-to-update-ref-d"),
    pytest.param("git update-ref -d refs/heads/topic>/dev/null", id="redirection-glued-to-the-ref"),
    pytest.param('git -C "$X" worktree remove wt', id="runtime-directory"),
    pytest.param("git -c alias.x='branch -D' x topic", id="git-alias-defined-on-the-line"),
    pytest.param("git -c alias.nuke='!rm -rf .worktrees/a' nuke", id="git-alias-running-rm"),
    pytest.param("alias nuke='git branch -D'\nnuke topic", id="shell-alias"),
    pytest.param("X='git branch -D topic'; eval \"$X\"", id="eval-of-a-variable"),
    pytest.param("eval git worktree remove wt", id="eval"),
    pytest.param("V=worktree; git $V remove wt", id="git-subcommand-from-a-variable"),
    pytest.param("IFS=x; C=gitxworktreexremovexwt; $C", id="glued-by-a-field-separator"),
    pytest.param("cd /tmp\ngit branch -D topic", id="second-line"),
    pytest.param("(cd /tmp && rm -rf build)", id="subshell"),
    pytest.param("{ git worktree remove wt; }", id="brace-group"),
    pytest.param("xargs rm -rf < list", id="runner"),
    pytest.param("find . -name x -exec rm -rf {} +", id="find-exec"),
    pytest.param("sudo -u me git worktree remove wt", id="runner-with-options"),
    pytest.param("$G branch -D topic", id="runtime-command-word"),
    pytest.param("env A=$H branch -D topic", id="expansion-before-the-command-word"),
    pytest.param("bash <<'EOF'\ngit branch -D topic\nEOF", id="heredoc-to-a-shell"),
    pytest.param('bash -c "ls; rm -rf $D"', id="script-handed-over"),
    pytest.param("git worktree --quiet remove wt", id="option-before-the-action"),
    pytest.param("git branch --delete --force topic", id="long-flags"),
    pytest.param("git branch -qD topic", id="combined-short-flags"),
    pytest.param("/bin/rm -fR wt", id="rm-by-path"),
    pytest.param("rm wt -r", id="flag-after-the-operand"),
    pytest.param('rm "$X"', id="rm-of-a-runtime-word"),
    pytest.param("R=rm; sudo $R -rf wt", id="rm-from-a-variable-behind-a-runner"),
    pytest.param("rm 2>&1 -rf wt", id="redirection-amid-the-flags"),
    pytest.param("git worktree \\\nremove wt", id="continued-line"),
    pytest.param("echo $(git branch -D topic)", id="command-substitution"),
    # The second review: the word that decides it given by a variable (the walk expands what the line assigns).
    pytest.param('A=remove; git worktree "$A" .worktrees/dirty', id="worktree-action-from-a-variable"),
    pytest.param('git worktree "$Q" remove wt', id="worktree-option-from-a-variable"),
    pytest.param('A=-D; git branch "$A" topic', id="branch-option-from-a-variable"),
    pytest.param('git update-ref "$OPT" refs/heads/topic', id="update-ref-option-from-a-variable"),
]


def _unanswered(cmd: str, cwd):
    """The answer given for a judgement that has not begun when its time is over."""
    return judging(cmd, cwd).out_of_time()


class TestAnswerWhenTimeIsOver:
    """A judgement that has come to nothing in time is answered for by what the line is (shell_lexer.guards_due,
    design §4.0, task a13520b9): a teardown is refused, anything else goes on."""

    @pytest.mark.parametrize(("cmd", "s4"), [*_due_rows("S4", _S4_ARGS), *[pytest.param(*p.values, True, id=p.id)
                                                                          for p in _TEARDOWNS],
                                             *[pytest.param(*p.values, False, id=p.id) for p in _NOT_TEARDOWNS]])
    def test_only_a_teardown_is_refused(self, tmp_path, cmd, s4):
        assert ("S4" in lx.guards_due(cmd)) is s4, cmd
        refusal = _unanswered(cmd, tmp_path).refusal
        assert (refusal is not None and refusal.variant == "timeout") is s4, (cmd, refusal)

    @pytest.mark.parametrize(("cmd", "_s5"), _due_rows("S5", _S5_ARGS))
    def test_a_commit_goes_on_with_its_reminder(self, tmp_path, cmd, _s5):
        due, judgement = lx.guards_due(cmd), _unanswered(cmd, tmp_path)
        assert "S5" in due, cmd
        if "S4" not in due:
            assert judgement.refusal is None and "未能完成，未拦截" in judgement.advice[-1], (cmd, judgement)

    @pytest.mark.parametrize(("cmd", "says"), [
        pytest.param("git branch -D topic", "git branch 带删除参数（-D）", id="branch"),
        pytest.param("git -c alias.x='branch -D' x topic", "git 子命令 x 是本行用 -c 定义的别名", id="git-alias"),
        pytest.param("IFS= read -r REPLY; $RUN branch", "命令词要到运行时才确定（$RUN）", id="runtime-command"),
        pytest.param("git --config-env=alias.drop-branch=CMD drop-branch topic",
                     "git 子命令 drop-branch 是本行用 --config-env 定义的别名", id="git-alias-from-the-environment"),
        pytest.param('A=remove; git worktree "$A" wt', "git worktree 后面的动作或选项要到运行时才确定（$A）",
                     id="worktree-action-from-a-variable"),
        pytest.param('git branch "$A" topic', "git branch 后面的动作或选项要到运行时才确定（$A）",
                     id="branch-option-from-a-variable"),
    ])
    def test_the_timeout_says_what_made_the_line_a_teardown(self, tmp_path, cmd, says):
        message = _unanswered(cmd, tmp_path).refusal.message
        assert "卡在：开始评估之前" in message and f"判为拆除的依据：{says}。" in message, message

    def test_a_timeout_while_the_line_is_read_says_what_made_it_a_teardown(self, tmp_path):
        """The budget is gone before the walk's first step: S4 stops reading the line and says why it read it."""
        repo = _repo(tmp_path / "main")
        wt = _worktree(repo, ".worktrees/wt1", "wt1")
        blocked, err, _ = _guard(f"git worktree remove {wt}", repo, TOO_LATE)
        assert blocked and "超时" in err and "（卡在：读命令行）" in err, err
        assert "判为拆除的依据：git worktree remove。" in err, err

    def test_a_reader_that_fails_leaves_the_words_on_the_line_to_decide(self, monkeypatch):
        """A defect in reading the line: the guards whose words it names are due."""
        def broken(*_args, **_kwargs):
            raise RecursionError("reading too deep")

        monkeypatch.setattr(lx, "_line_parts", broken)  # the one cut of a line, whoever reads it
        cmd = "git branch -D topic"
        lx._due.cache_clear()
        assert lx.guards_due(cmd) == {"S4": "读这一行时出错（RecursionError），按行里的词算"}
        assert _unanswered(cmd, "/tmp").refusal is not None
        lx._due.cache_clear()
        assert lx.guards_due("ls -la") == {}  # no guard's words: nothing to read, nothing to fail

    @pytest.mark.parametrize(("cmd", "refused", "says"), [
        pytest.param("git branch -D topic", True, "拒绝本次 worktree/分支拆除：读这条命令时出错（RecursionError）",
                     id="s4-blocks"),
        pytest.param("git commit -m done", False, "分支所有权检查未能完成，未拦截：读命令行时出错（RecursionError）",
                     id="s5-says-it-did-not-finish"),
    ])
    def test_a_reader_that_fails_is_answered_as_time_running_out_is(self, tmp_path, monkeypatch, cmd, refused, says):
        """The error must not get out of the judgement: a hook that fails lets its tool call run. S4 refuses,
        S5 says it did not finish."""
        def broken(*_args, **_kwargs):
            raise RecursionError("reading too deep")

        monkeypatch.setattr(lx, "_line_parts", broken)
        lx._due.cache_clear()
        blocked, err, notes = _guard(cmd, tmp_path)
        lx._due.cache_clear()
        assert blocked is refused and says in err + "\n".join(notes), (err, notes)

    def test_a_line_over_the_cap_is_due_by_its_words_unread(self, monkeypatch):
        """Past MAX_LINE the line is not read, so no crafted line costs the answer its margin (design §4.0)."""
        monkeypatch.setattr(lx, "_parts", lambda *_args, **_kwargs: pytest.fail("read a line over the cap"))
        lx._due.cache_clear()
        cmd = "cat <<'EOF'\n" + "x" * lx.MAX_LINE + "\nEOF\ngit commit -m done"
        said = f"这条命令长 {len(cmd)} 个字符，超过读命令行的上限 {lx.MAX_LINE}，按行里的词算"
        assert lx.guards_due(cmd) == {"S5": said}
        lx._due.cache_clear()

    @pytest.mark.parametrize(("opening", "closing"), [
        pytest.param("$((", "))", id="arithmetic"),
        pytest.param('bash -c "$(', ')"', id="shells-through-substitutions"),
    ])
    def test_a_line_nested_up_to_the_cap_costs_a_few_plain_readings(self, opening, closing):
        """Nested arithmetic once recursed to the interpreter's limit, rescanning what was left at every level
        (53 s on the development machine), and a shell handed its line through a substitution read each level
        twice over, again at every level below (41 s): what is asked once time is out must fit the answer's
        margin (design §4.0). Measured against one reading of a plain line as long, so it holds on any machine."""
        levels = (lx.MAX_LINE - 100) // (len(opening) + len(closing))
        nested = "rm -rf x; " + opening * levels + "y" + closing * levels
        plain = "rm -rf x; echo " + "a" * (len(nested) - 15)

        def took(cmd: str) -> float:
            lx._due.cache_clear()
            started = time.perf_counter()
            assert "S4" in lx.guards_due(cmd)
            return time.perf_counter() - started

        base = min(took(plain) for _ in range(2))
        assert took(nested) < 12 * base + 0.05, (base, len(nested))
        lx._due.cache_clear()

    @pytest.mark.parametrize("crafted", [
        pytest.param(lambda n: "git branch -D topic; cat 💡<<EOF" + "(" * n + "\n" + "💡" * n + "\nEOF\n",
                     id="parentheses-after-a-heredoc"),  # the third review's line: 1.39 s
        pytest.param(lambda n: "git branch -D topic; cat" + "(" * (2 * n), id="parentheses-glued-to-a-word"),
        pytest.param(lambda n: "git branch -D topic; cat <<EOF\n" + "💡" * (2 * n - 40) + "\nEOF\n",
                     id="a-heredoc-eight-times-as-long-written-out"),
        pytest.param(lambda n: "echo|" * (2 * n // 5) + "xargs rm -rf x", id="long-pipeline"),
    ])
    def test_a_crafted_line_up_to_the_cap_costs_a_few_plain_readings(self, crafted):
        """What is read before a judgment is charged (the whole line, its heredocs written out as the words they
        become, each command of it) must not cost the answer its margin either (design §4.0)."""
        line = crafted((lx.MAX_LINE - 200) // 2)
        plain = "rm -rf x; echo " + "a" * (len(line) - 15)

        def took(cmd: str) -> float:
            lx._due.cache_clear()
            started = time.perf_counter()
            assert "S4" in lx.guards_due(cmd)
            return time.perf_counter() - started

        base = min(took(plain) for _ in range(2))
        assert took(line) < 12 * base + 0.05, (base, len(line))
        lx._due.cache_clear()

    def test_a_line_no_guard_reads_is_neither_walked_nor_assessed(self, tmp_path, monkeypatch):
        """No reading for S4 or S5 (S3 reads every shell command on its own), and nothing assessed."""
        monkeypatch.setattr(line_walk, "_read_each_way", lambda *_args: pytest.fail("walked a line no guard reads"))
        monkeypatch.setattr(teardown_guard, "assess", lambda *_args, **_kwargs: pytest.fail("assessed it"))
        blocked, err, _ = _guard(BACKGROUND_E2E_LINE, tmp_path)
        assert not blocked, err
