"""Which directory, repository and branch each command of a line works on, read once for S4 and S5."""

from __future__ import annotations

import pytest

from aiteam.services.tool_guard import places
from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.line_walk import UNPAIRED

from ._guarding import commit_targets, guard, readings
from ._repos import (
    build_worktree_scenario,
    seed_ownership_repo,
)

# ---------------------------------------------------------------------------
# S5: commit-time branch ownership - which repository a commit runs in
#
# Regression root (2026-08-19, user-reported false block): the probe cwd was
# found by a regex that only saw `git -C <dir> commit`. A `cd <wt> && git commit`
# left the probe on the session cwd (the main checkout), so a commit made inside
# an isolated worktree was judged against the main repo's HEAD and hard-blocked
# as "landing on someone else's branch" - the exact isolation the guard tells
# you to create. The fix resolves the running cwd through the same cd/`git -C`
# machinery S4 uses; these tests pin both the parser and the in-process verdict.
# The claims themselves are tested in test_branch_claim.py.
# ---------------------------------------------------------------------------


def _commit_cwds(cmd: str, base_cwd: str) -> list[str]:
    return [commit["cwd"] for commit in commit_targets(cmd, base_cwd)]


class TestCommitTargets:
    """Unit: where each `git commit` on the line runs, and what about it is unknowable."""

    def test_cd_prefix_chain_resolves_to_worktree(self, tmp_path):
        _, _, wt = seed_ownership_repo(tmp_path)
        cmd = f"cd {wt} && git add . && git commit -m docs"
        assert _commit_cwds(cmd, str(tmp_path / "main")) == [str(wt)]

    def test_git_dash_c_resolves_to_worktree(self, tmp_path):
        _, _, wt = seed_ownership_repo(tmp_path)
        cmd = f"git -C {wt} commit --allow-empty -m docs"
        assert _commit_cwds(cmd, str(tmp_path / "main")) == [str(wt)]

    def test_subshell_cd_resolves_to_worktree(self, tmp_path):
        _, _, wt = seed_ownership_repo(tmp_path)
        cmd = f"(cd {wt} && git commit --allow-empty -m docs)"
        assert _commit_cwds(cmd, str(tmp_path / "main")) == [str(wt)]

    def test_a_subshell_cd_does_not_leak_out(self, tmp_path):
        _, _, wt = seed_ownership_repo(tmp_path)
        assert _commit_cwds(f"(cd {wt} && make); git commit -m x", "/base") == ["/base"]

    def test_bare_commit_uses_base_cwd(self, tmp_path):
        assert commit_targets("git commit -m x", str(tmp_path)) == [
            {"cwd": str(tmp_path), "unresolved": "", "after_switch": False}]

    def test_quoted_literal_is_not_a_commit(self):
        assert commit_targets('echo "git commit -m x"', "/base") == []

    def test_no_commit_returns_nothing(self):
        assert commit_targets("git status && git log", "/base") == []

    @pytest.mark.parametrize(("cmd", "token"), [
        pytest.param('cd "$X" && git commit -m x', "$X", id="cd-variable"),
        pytest.param('git -C "$W" commit -m x', "$W", id="dash-C-variable"),
        pytest.param('cd "$X" && cd sub && git commit -m x', "$X", id="relative-step-keeps-it"),
    ])
    def test_a_runtime_directory_is_carried_as_unresolved(self, cmd, token):
        assert [c["unresolved"] for c in commit_targets(cmd, "/base")] == [token]

    def test_an_absolute_cd_starts_over_from_known_ground(self, tmp_path):
        assert commit_targets(f'cd "$X"; cd {tmp_path} && git commit -m x', "/base")[0]["unresolved"] == ""

    @pytest.mark.parametrize(("cmd", "cwd"), [
        pytest.param("echo x\\ #1 && git commit -m x", "/base", id="hash-after-an-escaped-space"),
        pytest.param("git -C /repo#1 commit -m x", "/repo#1", id="hash-inside-a-word"),
    ])
    def test_a_hash_that_does_not_start_a_word_is_no_comment(self, cmd, cwd):
        assert _commit_cwds(cmd, "/base") == [cwd]

    def test_a_directory_change_inside_compound_syntax_is_unknown(self):
        commit = commit_targets("if false; then cd /other; fi; git commit -m x", "/base")[0]
        assert commit["unresolved"] and commit["cwd"] == "/base"

    @pytest.mark.parametrize(("cmd", "cwd", "unresolved"), [
        pytest.param('cd -- "$X" && git commit -m x', "{base}", "$X", id="dashdash-variable"),
        pytest.param("cd -- {abs} && git commit -m x", "{abs}", "", id="dashdash-literal"),
        pytest.param("cd -P {abs} && git commit -m x", "{abs}", "", id="option"),
        pytest.param("cd - && git commit -m x", "{base}", "$OLDPWD", id="previous-directory"),
    ])
    def test_cd_options_and_dashdash_are_not_the_directory(self, tmp_path, cmd, cwd, unresolved):
        (tmp_path / "abs").mkdir()
        where = {"base": str(tmp_path), "abs": str(tmp_path / "abs")}  # both there: only the reading is at stake
        assert commit_targets(cmd.format(**where), str(tmp_path)) == [
            {"cwd": cwd.format(**where), "unresolved": unresolved, "after_switch": False}]

    @pytest.mark.parametrize(("cmd", "after_switch"), [
        pytest.param("git checkout feature && git commit -m x", True, id="checkout"),
        pytest.param("git switch -c topic; git commit -m x", True, id="switch"),
        pytest.param("git checkout -- a.txt && git commit -m x", False, id="restore-files"),
        pytest.param("git commit -m x && git checkout main", False, id="switch-after"),
        pytest.param("git checkout -b topic -- && git commit -m x", True, id="dashdash-without-paths"),
        pytest.param("git checkout main -- a.txt && git commit -m x", False, id="restore-from-a-tree"),
        pytest.param("echo git checkout main && git commit -m x", False, id="printed-not-run"),
        pytest.param("case t in t) git checkout t ;; esac; git commit -m x", True, id="inside-case"),
        pytest.param("if true; then env git checkout t; fi; git commit -m x", True, id="not-headed-by-git-in-a-body"),
    ])
    def test_a_branch_switch_earlier_on_the_line_is_flagged(self, cmd, after_switch):
        assert [c["after_switch"] for c in commit_targets(cmd, "/base")] == [after_switch]


@pytest.mark.parametrize(("tokens", "destination"), [
    pytest.param(["cd", "/abs"], ("/abs", ""), id="plain"),
    pytest.param(["cd", "--", "$W"], ("", "$W"), id="dashdash"),
    pytest.param(["cd", "-P", "--", "/abs"], ("/abs", ""), id="option-then-dashdash"),
    pytest.param(["cd", "-"], ("", "$OLDPWD"), id="previous-directory"),
    pytest.param(["cd"], ("~", ""), id="bare-goes-home"),
    pytest.param(["cd", "--"], ("~", ""), id="bare-after-dashdash"),
])
def test_cd_destination_skips_options_and_dashdash(tokens, destination):
    """Shared by S4 and S5: `cd -- "$W"` names $W, not a directory called `--`."""
    assert places.cd_destination(tokens, 0) == destination


@pytest.mark.parametrize(("cmd", "kinds"), [
    pytest.param("(cd x && make); git commit", ["(", "cmd", "cmd", ")", "cmd"], id="subshell"),
    pytest.param("{ git checkout t; }; git commit", ["{", "cmd", "}", "cmd"], id="brace-group"),
    pytest.param('echo "{" x; git commit', ["cmd", "cmd"], id="quoted-brace"),
    pytest.param("cd $(git rev-parse --show-toplevel) && git commit", ["cmd", "cmd"], id="substitution"),
    pytest.param("f() { git commit; }", ["cmd", "}"], id="function"),  # `{` after f() is paired by lx.Syntax
    pytest.param("git commit -m x 2>&1 | tail -3", ["cmd", "cmd"], id="redirection"),
    pytest.param("make\n# 1) run the tests\ngit commit", ["cmd", "cmd"], id="comment"),
    pytest.param('echo $# "a # b)"; git commit', ["cmd", "cmd"], id="not-a-comment"),
    pytest.param("(git commit)", ["(", "cmd", ")"], id="brackets-against-words"),
    pytest.param("f(){ true; }; git commit", ["cmd", "}", "cmd"], id="function-brace-against-parens"),
    pytest.param("echo ${HOME} {a,b}; git commit", ["cmd", "cmd"], id="braces-inside-words"),
])
def test_line_parts_cut_brackets_only_where_a_command_word_stands(cmd, kinds):
    assert [part[0] for part in lx._line_parts(cmd)] == kinds


@pytest.mark.parametrize("cmd", [
    pytest.param("if true; then git commit -m x", id="if-without-fi"),
    pytest.param("(cd /x; git commit -m x", id="open-paren"),
    pytest.param("git commit -m x; done", id="stray-done"),
])
def test_a_line_that_does_not_pair_up_is_unknown(cmd):
    assert commit_targets(cmd, "/base")[0]["unresolved"] == UNPAIRED


class TestSameLineLiteralAssignments:
    """Task 3adfedf9 (E): S4 and S5 read `W=/abs; ... "$W"` as plainly as the literal.

    One shared walk (_readings) expands a name assigned an absolute path
    earlier on the same line; anything the shell would not expand that way, or
    that is not known for certain, stays a runtime value.
    """

    @staticmethod
    def _tokens(cmd: str) -> list[list[str]]:
        return [command.tokens for reading in readings(cmd, "/base") for command in reading.commands]

    @pytest.mark.parametrize(("cmd", "expected"), [
        pytest.param('W=/abs/wt; git -C "$W" commit -m x', [["git", "-C", "/abs/wt", "commit", "-m", "x"]],
                     id="dash-C"),
        pytest.param('W=/abs/wt && cd "$W" && git commit', [["cd", "/abs/wt"], ["git", "commit"]], id="cd"),
        pytest.param('W=/abs; cd "${W}/sub"', [["cd", "/abs/sub"]], id="braces"),
        pytest.param("W=/abs; cd $W", [["cd", "/abs"]], id="unquoted-plain"),
        pytest.param('W="/a b"; cd "$W"', [["cd", "/a b"]], id="quoted-spaces"),
        pytest.param('export W=/abs; cd "$W"', [["export", "W=/abs"], ["cd", "/abs"]], id="export"),
        pytest.param('W=/a; X="$W/b"; cd "$X"', [["cd", "/a/b"]], id="chained"),
        pytest.param('W=/a; for f in x; do :; done; cd "$W"', [[":"], ["cd", "/a"]], id="before-a-loop"),
        pytest.param('W=/a; (:; W=/safe; :); cd "$W"', [[":"], [":"], ["cd", "/a"]], id="a-subshell-restores"),
        # Ruling D5 (task 8fd94cd7): a relative literal is a literal too, and a literal
        # for loop leaves its variable at the last value, as the shell does.
        pytest.param('W=rel/dir; cd "$W"', [["cd", "rel/dir"]], id="relative-value"),
        pytest.param('W=/a; for W in /b; do true; done; cd "$W"', [["true"], ["cd", "/b"]], id="for-loop"),
        # bash splits an unquoted value, zsh does not: the line is read both ways (design §3.5 table four)
        pytest.param('W="/a b"; cd $W', [["cd", "/a", "b"], ["cd", "/a b"]], id="unquoted-read-by-bash-and-zsh"),
    ])
    def test_a_literal_absolute_path_is_expanded(self, cmd, expected):
        assert self._tokens(cmd) == expected

    @pytest.mark.parametrize("cmd", [
        pytest.param("W=/abs; cd '$W'", id="single-quoted"),
        pytest.param('W=/abs cd "$W"', id="prefix-assignment"),
        pytest.param('W=$(pwd); cd "$W"', id="substitution"),
        pytest.param('W=/a; W=$(pwd); cd "$W"', id="reassigned"),
        pytest.param('W=/a; read W; cd "$W"', id="rebound"),
        pytest.param('cd "$W"', id="never-assigned"),
        pytest.param('W=/real; false && W=/safe; cd "$W"', id="after-and"),
        pytest.param('W=/real; true || W=/safe; cd "$W"', id="after-or"),
        pytest.param('W=/a | true; cd "$W"', id="pipeline"),
        pytest.param('W=/a & cd "$W"', id="background"),
        pytest.param('{ W=/a; }; cd "$W"', id="group"),
        pytest.param('(W=/a); cd "$W"', id="subshell"),
        pytest.param('if true; then W=/a; fi; cd "$W"', id="compound"),
        pytest.param('W=/a; for W in $X; do true; done; cd "$W"', id="for-loop-over-a-variable"),
        pytest.param('W=/a; W+=/b; cd "$W"', id="appended"),
        pytest.param('W=/a; if true; then W+=/b; fi; cd "$W"', id="appended-inside-compound"),
    ])
    def test_anything_else_stays_a_runtime_value(self, cmd):
        assert self._tokens(cmd)[-1][-1] == "$W"

    def test_s5_probes_the_repository_the_variable_names(self, tmp_path):
        _, _, wt = seed_ownership_repo(tmp_path)
        cmd = f'W={wt}; cd "$W" && git commit -m docs'
        assert commit_targets(cmd, str(tmp_path / "main")) == [
            {"cwd": str(wt), "unresolved": "", "after_switch": False}]

    def test_s4_assesses_a_worktree_named_through_a_variable(self, tmp_path):
        """Before E this was blocked as "cannot resolve the target"; now the worktree itself is assessed."""
        dirty = build_worktree_scenario(tmp_path, "dirty")
        blocked, err, _ = guard(f'W="{dirty}"; git worktree remove --force "$W"', tmp_path / "main")
        assert blocked and "未提交" in err and "解析不出" not in err

    def test_s4_does_not_trust_a_conditional_reassignment(self, tmp_path):
        """`false && W=<clean>` never runs: W still names the dirty worktree, so the target is unknown."""
        dirty = build_worktree_scenario(tmp_path, "dirty")
        clean = tmp_path / "elsewhere"
        clean.mkdir()
        cmd = f'W="{dirty}"; false && W="{clean}"; git worktree remove --force "$W"'
        blocked, err, _ = guard(cmd, tmp_path / "main")
        assert blocked and "解析不出" in err

    def test_s4_blocks_a_teardown_on_a_line_that_does_not_pair_up(self, tmp_path):
        clean = build_worktree_scenario(tmp_path, "clean_landed")
        blocked, err, _ = guard(f'if true; then git worktree remove "{clean}"', tmp_path / "main")
        assert blocked and "不成对" in err

    def test_s4_lets_a_clean_worktree_named_through_a_variable_go(self, tmp_path):
        clean = build_worktree_scenario(tmp_path, "clean_landed")
        blocked, err, _ = guard(f'W="{clean}" && git worktree remove "$W"', tmp_path / "main")
        assert not blocked, err
