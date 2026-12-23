"""S4 on real repositories: what a teardown would lose, whatever the spelling (task 1c97d7d9 onwards).

The assessment and the parsing on their own are in test_teardown_guard.py.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
from unittest.mock import patch

import pytest

from aiteam.services.tool_guard.look import DID_NOT_RUN, Look
from aiteam.services.tool_guard.teardown_guard import Assessment

from ._guarding import HOST, NO_HURRY, advised, git_answered_by, guard
from ._repos import (
    build_detached_worktree,
    build_long_lived_parent_worktree,
    build_worktree_scenario,
    commit_file,
    git,
    git_out,
    init_repo,
    repo_with_worktrees,
)


def orphan_commits(path: str, rev: str, **kwargs) -> tuple[bool, list[str]]:
    return Assessment(Look(), HOST, NO_HURRY).orphan_commits(path, rev, **kwargs)


# ===========================================================================
# Safety Rule S4: Worktree teardown protection ("never tear down unlanded work")
# ===========================================================================


class TestSafetyS4WorktreeTeardown:
    """S4: git worktree remove / git branch -D / rm -rf against a worktree dir.

    Each scenario builds a real, throwaway git repo (see _build_worktree_scenario)
    so the git status/merge-base/upstream reads are exercised for real, not mocked.
    """

    def test_clean_landed_worktree_removable(self, tmp_path):
        """Clean worktree whose HEAD is fully merged into master must be allowed,
        with the advisory that the branch itself survives the removal."""
        wt = build_worktree_scenario(tmp_path, "clean_landed")
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)
        assert any("worktree-scenario" in w and "不会删除" in w for w in warnings)

    def test_dirty_worktree_hard_blocks(self, tmp_path):
        """Uncommitted/untracked changes must hard-block, regardless of ancestry."""
        wt = build_worktree_scenario(tmp_path, "dirty")
        blocked, err, _ = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert blocked
        assert "未提交" in err

    def test_dirty_worktree_hard_blocks_even_with_force(self, tmp_path):
        """--force must not bypass the guard: it is exactly the flag that skips
        git's own dirty-tree check, so the guard treats it as more dangerous,
        not as authorization to proceed."""
        wt = build_worktree_scenario(tmp_path, "dirty")
        blocked, _, _ = guard(f'git worktree remove --force "{wt}"', tmp_path / "main")
        assert blocked

    def test_local_unmerged_commit_on_attached_branch_is_removable(self, tmp_path):
        """A commit that exists only on this branch, never merged, no upstream:
        removing the WORKTREE cannot lose it, because `git worktree remove` does
        not delete the branch (measured 2026-08-14). Allowed, with the advisory.

        Before 2026-08-14 this hard-blocked - the block that fired on every
        finished-but-unmerged worktree and, on a long-lived parent branch, turned
        one own commit into 810 phantom ones."""
        wt = build_worktree_scenario(tmp_path, "local_unlanded")
        main_repo = tmp_path / "main"
        head = git_out(["rev-parse", "HEAD"], wt)
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', main_repo)
        assert not blocked, err
        assert any("worktree-scenario" in w and "不会删除" in w for w in warnings)
        # The premise, asserted rather than assumed: the removal really is lossless.
        git(["worktree", "remove", wt], main_repo)
        assert git_out(["rev-list", head, "--not", "--branches", "--remotes", "--tags"], main_repo) == ""

    def test_pushed_unmerged_commit_is_removable(self, tmp_path):
        """A commit pushed to a configured upstream but not yet merged: doubly
        safe (branch ref + remote-tracking ref), so no block."""
        wt = build_worktree_scenario(tmp_path, "pushed_unmerged")
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_locally_merged_but_unpushed_worktree_is_removable(self, tmp_path):
        """Regression for task 1c97d7d9: a branch merged into local master with a
        real merge commit must be treated as landed and allowed, even when
        origin/master is deliberately stale/behind (batch-push workflow - push is
        done by the user later, not on every local merge). Landed-ness must be
        judged against the local main branch, not a possibly-lagging origin ref."""
        wt = build_worktree_scenario(tmp_path, "local_merged_unpushed")
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_content_reproduced_on_master_worktree_removable(self, tmp_path):
        """Historical sample from task a1b6a1bf (wf_a69e7d46-a66-2): a branch never
        merged into master whose content was independently reproduced elsewhere.
        Allowed - now for the simpler reason that its branch ref still holds it."""
        wt = build_worktree_scenario(tmp_path, "reproduced_all_on_master")
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_partially_reproduced_content_no_longer_blocks(self, tmp_path):
        """Historical sample from task a1b6a1bf (wf_a69e7d46-a66-1): only SOME
        commits ahead of master are patch-id equivalent. The old criterion called
        that "mixed, therefore unsafe" and hard-blocked; under reachability it is
        plainly safe - both commits stay on refs/heads/worktree-scenario after the
        worktree is gone. Kept as a regression pin for the criterion change."""
        wt = build_worktree_scenario(tmp_path, "reproduced_some_on_master")
        main_repo = tmp_path / "main"
        head = git_out(["rev-parse", "HEAD"], wt)
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', main_repo)
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)
        git(["worktree", "remove", wt], main_repo)
        assert git_out(["rev-list", head, "--not", "--branches", "--remotes", "--tags"], main_repo) == ""

    def test_rm_rf_dirty_worktree_dir_hard_blocks_same_as_worktree_remove(self, tmp_path):
        """rm -rf on a .claude/worktrees/ path bypasses git's own safety net
        entirely - uncommitted work there has no ref to fall back on, so it must
        be caught by the same assessment as `git worktree remove`."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        wt_dir = main_repo / ".claude" / "worktrees" / "scenario"
        git(["worktree", "add", str(wt_dir), "-b", "worktree-scenario"], main_repo)
        commit_file(wt_dir, "extra.txt", "committed work\n", "committed work")
        (wt_dir / "in-flight.txt").write_text("never committed anywhere\n")

        blocked, err, _ = guard(f'rm -rf "{wt_dir}"', main_repo)
        assert blocked
        assert "rm -rf" in err
        assert "未提交" in err

    def test_rm_rf_clean_worktree_dir_allowed(self, tmp_path):
        """Same rm -rf, clean tree, committed work on an attached branch: the
        branch ref keeps every commit, so there is nothing to hard-block."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        wt_dir = main_repo / ".claude" / "worktrees" / "scenario"
        git(["worktree", "add", str(wt_dir), "-b", "worktree-scenario"], main_repo)
        commit_file(wt_dir, "extra.txt", "committed work\n", "committed work")

        blocked, err, warnings = guard(f'rm -rf "{wt_dir}"', main_repo)
        assert not blocked, err
        assert any("worktree-scenario" in w and "不会删除" in w for w in warnings)

    def test_branch_dash_capital_d_hard_blocks_unmerged_worktree_branch(self, tmp_path):
        """git branch -D on a worktree-prefixed branch with unmerged, unpushed
        commits must hard-block, same as the worktree-remove path."""
        wt = build_worktree_scenario(tmp_path, "local_unlanded")
        main_repo = tmp_path / "main"
        # Detach the worktree branch's checkout first - git refuses to delete a
        # branch checked out in another worktree regardless of -D, so remove the
        # worktree registration (not the branch) to exercise the branch-D path
        # against an orphaned-but-unmerged branch, same as a post-removal cleanup.
        git(["worktree", "remove", "--force", wt], main_repo)

        blocked, err, _ = guard("git branch -D worktree-scenario", main_repo)
        assert blocked
        assert "强删分支" in err

    def test_branch_dash_capital_d_allows_landed_branch(self, tmp_path):
        """git branch -D on a branch that is fully merged (or never diverged)
        must not be blocked."""
        wt = build_worktree_scenario(tmp_path, "clean_landed")
        main_repo = tmp_path / "main"
        git(["worktree", "remove", wt], main_repo)

        blocked, err, _ = guard("git branch -D worktree-scenario", main_repo)
        assert not blocked, err

    def test_worktree_remove_nonexistent_path_not_crash_no_block(self, tmp_path):
        """A path that doesn't resolve to a real worktree must be skipped
        silently (git itself will report the real error) - the guard must never
        crash or falsely block on an assessment it could not perform."""
        blocked, err, _ = guard('git worktree remove "/no/such/path/at/all"', tmp_path)
        assert not blocked, err

    def test_unrelated_bash_command_not_affected_by_s4(self):
        """S4 must not fire (or slow anything down) for ordinary Bash commands."""
        warnings = advised("Bash", {"command": "git status"})
        assert not any("worktree" in w.lower() for w in warnings)


# ===========================================================================
# Safety Rule S4 (2026-08-14 re-aim): criterion is git reachability, not
# "has this landed on the default branch"
# ===========================================================================


class TestSafetyS4ReachabilityCriterion:
    """The two defects the 2026-08-14 rework fixes, each as a real git repo.

    (1) Wrong target: `git worktree remove` does NOT delete branches (measured:
        after removing a worktree whose HEAD is attached, the branch ref is still
        there and `git rev-list <sha> --not --branches --remotes --tags` is empty).
        Only a DETACHED worktree can orphan commits. Hard-blocking committed work
        on an attached branch protects nothing and blocks routine cleanup.
    (2) Wrong baseline: comparing against origin/HEAD's master/main explodes on
        long-lived parent branches (real sample: 810 "not equivalent" commits vs 1
        that is actually the branch's own work).
    """

    def test_long_lived_parent_branch_worktree_is_removable(self, tmp_path):
        """Defect 2: a clean worktree cut from a long-lived parent branch must be
        removable. Its commits stay reachable from refs/heads/worktree-scenario
        (and from the parent branch), so nothing can be lost by removing the
        worktree - the only honest output is an advisory that the branch stays."""
        wt = build_long_lived_parent_worktree(tmp_path, parent_commits=5)
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert "OS BLOCK" not in err
        assert any("worktree-scenario" in w and "不会删除" in w for w in warnings)

    def test_detached_head_orphan_commit_still_hard_blocks(self, tmp_path):
        """Defect 1's flip side: detached HEAD is the case that really orphans
        commits, so it must stay hard-blocked - and the message must name the
        orphan commits, since "unreachable from every ref" is the actual reason,
        not "not merged into master"."""
        wt, head = build_detached_worktree(tmp_path, "orphan")
        blocked, err, _ = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert blocked
        assert "游离" in err
        assert head[:7] in err

    def test_detached_head_already_covered_by_a_ref_is_removable(self, tmp_path):
        """Detached, but every reachable commit is also reachable from master:
        nothing is orphaned, so no block."""
        wt, _head = build_detached_worktree(tmp_path, "contained")
        blocked, err, warnings = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_detached_head_with_dirty_tree_still_hard_blocks(self, tmp_path):
        """Dirty beats everything: uncommitted work has no ref at all."""
        wt, _head = build_detached_worktree(tmp_path, "contained")
        (pathlib.Path(wt) / "scratch.txt").write_text("in flight\n")
        blocked, err, _ = guard(f'git worktree remove --force "{wt}"', tmp_path / "main")
        assert blocked
        assert "未提交" in err

    def test_branch_d_covered_by_long_lived_parent_is_allowed(self, tmp_path):
        """Defect 2 on the `git branch -D` path: a branch cut from a long-lived
        parent, carrying no commits of its own, is 5 commits "unlanded" relative to
        master and 0 relative to reality. Deleting the ref loses nothing."""
        wt = build_long_lived_parent_worktree(tmp_path, parent_commits=5, own_commits=0)
        main_repo = tmp_path / "main"
        git(["worktree", "remove", wt], main_repo)

        blocked, err, warnings = guard("git branch -D worktree-scenario", main_repo)
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_branch_d_covered_by_remote_ref_is_allowed(self, tmp_path):
        """A branch whose commits are on a remote-tracking ref survives its own
        deletion: refs/remotes/origin/... still reaches them."""
        wt = build_worktree_scenario(tmp_path, "pushed_unmerged")
        main_repo = tmp_path / "main"
        git(["worktree", "remove", wt], main_repo)

        blocked, err, warnings = guard("git branch -D worktree-scenario", main_repo)
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    def test_branch_d_true_orphan_hard_blocks_and_names_the_commit(self, tmp_path):
        """The self-exclusion trap: `git rev-list <b> --not --branches --remotes
        --tags` counts <b> itself and is therefore empty for EVERY live branch -
        a blanket false allow. This case only blocks if refs/heads/<b> is filtered
        out of the exclusion list, so it pins that behaviour."""
        wt = build_worktree_scenario(tmp_path, "local_unlanded")
        main_repo = tmp_path / "main"
        head = git_out(["rev-parse", "HEAD"], wt)
        git(["worktree", "remove", "--force", wt], main_repo)

        blocked, err, _ = guard("git branch -D worktree-scenario", main_repo)
        assert blocked
        assert "强删分支" in err
        assert head[:7] in err

    def test_branch_d_checks_every_operand_not_just_the_first(self, tmp_path):
        """`git branch -D a b` deletes both. Examining only the first operand
        would wave the second one through unexamined - false ALLOW. Here the
        first branch is safely contained in master and the second is the orphan."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        git(["branch", "worktree-safe"], main_repo)  # points at master, loses nothing
        git(["checkout", "-q", "-b", "worktree-risky"], main_repo)
        head = commit_file(main_repo, "only-here.txt", "orphan work\n", "orphan work")
        git(["checkout", "-q", "master"], main_repo)

        blocked, err, _ = guard("git branch -D worktree-safe worktree-risky", main_repo)
        assert blocked
        assert "worktree-risky" in err
        assert head[:7] in err

    def test_orphan_probe_failure_blocks_worktree_removal(self, tmp_path):
        """Fail-closed: an undeterminable reachability probe on a detached HEAD
        must block. A false ALLOW loses work silently; a false BLOCK costs one
        --force."""
        wt, _head = build_detached_worktree(tmp_path, "contained")
        with patch.object(Assessment, "orphan_commits", return_value=(False, [])):
            blocked, err, _ = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert blocked
        assert "探测失败" in err

    def test_orphan_probe_failure_blocks_branch_deletion(self, tmp_path):
        """Same fail-closed rule on the branch -D path."""
        wt = build_worktree_scenario(tmp_path, "clean_landed")
        main_repo = tmp_path / "main"
        git(["worktree", "remove", wt], main_repo)
        with patch.object(Assessment, "_unreached", return_value=(False, [])):
            blocked, err, _ = guard("git branch -D worktree-scenario", main_repo)
        assert blocked
        assert "探测失败" in err

    def test_orphan_commits_reports_undetermined_on_non_repo(self, tmp_path):
        """The probe itself must say "undetermined" rather than "nothing found"
        when git cannot answer - that distinction is what makes fail-closed work."""
        determined, orphans = orphan_commits(str(tmp_path), "HEAD")
        assert determined is False
        assert orphans == []

    def test_orphan_probe_survives_hundreds_of_refs(self, tmp_path):
        """Exclusions go through `rev-list --stdin`: a repo with hundreds of refs
        must not blow the argv limit (the reason the list is not spliced into the
        command line)."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        head = git_out(["rev-parse", "HEAD"], main_repo)
        for i in range(400):
            git(["tag", f"very-long-tag-name-for-argv-pressure-{i:04d}"], main_repo)
        determined, orphans = orphan_commits(str(main_repo), head)
        assert determined is True
        assert orphans == []


# ===========================================================================
# Safety Rule S4 (2026-08-14 round 2): the adversarial review of the re-aim
#
# Every case below was first reproduced on a real repo as a false ALLOW that
# really destroyed work (the reviewers ran the allowed command and then verified
# the loss with rev-list / the filesystem). They are grouped here rather than
# merged into the classes above so the attack surface stays legible: command
# recognition, mutual alibi, probe failure, and "git cannot get it back" content
# that lives outside commits.
# ===========================================================================


class TestSafetyS4AdversarialRound2:
    """Round-2 hardening. Each test names the false ALLOW it pins shut."""

    # -- command recognition -------------------------------------------------

    @pytest.mark.parametrize(
        "flags",
        ["--force", "-f", "-ff", "-f -f", "--force --force", "-f --", "--"],
    )
    def test_dirty_worktree_blocks_for_every_force_spelling(self, tmp_path, flags):
        """`-ff` and `-f --` used to skip the whole S4 evaluation: the flag filter
        removed only the literal '--force'/'-f', so '-ff' and '--' were taken for
        the path operand and no path resolved. `-ff` is not exotic - it is what
        git itself tells you to use on a locked worktree, which is exactly how CC
        creates review worktrees."""
        wt = build_worktree_scenario(tmp_path, "dirty")
        blocked, err, _ = guard(f'git worktree remove {flags} "{wt}"', tmp_path / "main")
        assert blocked, f"{flags} bypassed the guard"
        assert "未提交" in err

    @pytest.mark.parametrize(
        "cmd",
        [
            "git worktree remove",
            'git worktree remove --force "$WT"',
            "git worktree list --porcelain | xargs git worktree remove",
        ],
    )
    def test_unresolvable_worktree_target_blocks(self, tmp_path, cmd):
        """A teardown verb whose target cannot be pinned down is the one case
        where silence is indistinguishable from safety - so it blocks."""
        main_repo, _ = repo_with_worktrees(tmp_path, {"wf_a": False})
        blocked, err, _ = guard(cmd, main_repo)
        assert blocked
        assert "解析不出" in err

    @pytest.mark.parametrize(
        "cmd",
        [
            "git branch --delete --force worktree-risky",
            "git branch --force --delete worktree-risky",
            "git branch -D -f worktree-risky",
            "git branch -f -D worktree-risky",
            "git branch -q -D worktree-risky",
            "git branch -D worktree-risky # cleanup",
            "git branch \\\n    -D worktree-risky",
            "git branch -D -- worktree-risky",
            "git update-ref -d refs/heads/worktree-risky",
            "(git branch -D worktree-risky)",
        ],
    )
    def test_every_ref_deletion_spelling_is_recognized(self, tmp_path, cmd):
        """One regex per spelling leaked: --delete --force, -D -f, -q -D, line
        continuations and update-ref all deleted the ref while the guard stayed
        quiet. Recognition is now on tokens, so a flag is a flag however spelled."""
        repo = self._repo_with_orphan_branch(tmp_path)
        blocked, err, _ = guard(cmd, repo)
        assert blocked, f"{cmd!r} bypassed the guard"
        assert "worktree-risky" in err

    @pytest.mark.parametrize(
        "cmd",
        [
            "git branch --list 'worktree-*' | xargs git branch -D",
            "for b in $(git branch --list 'worktree-*'); do git branch -D $b; done",
            'git branch -D "$BRANCH"',
        ],
    )
    def test_batch_ref_deletion_without_literal_operands_blocks(self, tmp_path, cmd):
        """Operands that only exist at runtime (xargs, $var, command substitution)
        cannot be probed, so they take the conservative branch and ask for an
        explicit branch name."""
        repo = self._repo_with_orphan_branch(tmp_path)
        blocked, err, _ = guard(cmd, repo)
        assert blocked, f"{cmd!r} bypassed the guard"
        assert "解析不出" in err

    def test_ref_deletion_is_probed_in_the_repo_it_targets(self, tmp_path):
        """`git -C <repo>` and `cd <repo> &&` are how an agent deletes a branch
        without changing the session's cwd. Probing the event cwd instead found
        no such branch, read that as "nothing to lose" and allowed it."""
        repo = self._repo_with_orphan_branch(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        for cmd in (
            f'git -C "{repo}" branch -D worktree-risky',
            f'cd "{repo}" && git branch -D worktree-risky',
            f'git --git-dir="{repo}/.git" branch -D worktree-risky',
        ):
            blocked, err, _ = guard(cmd, elsewhere)
            assert blocked, f"{cmd!r} bypassed the guard"
            assert "worktree-risky" in err

    def test_quoted_command_text_is_not_a_deletion(self, tmp_path):
        """The flip side of wider recognition: a branch name inside a commit
        message is text, not a command. Tokenizing (rather than regexing the raw
        line) is what keeps this from becoming a false block."""
        repo = self._repo_with_orphan_branch(tmp_path)
        blocked, _, _ = guard(
            'git commit --allow-empty -m "cleanup: git branch -D worktree-risky"', repo
        )
        assert not blocked

    # -- scope: the branch is the last thing holding the commits -------------

    def test_worktree_removal_then_branch_delete_blocks(self, tmp_path):
        """The compound attack the re-aim opened up: removing the worktree is
        allowed (the branch survives), and the follow-up `git branch -D` used to
        be out of scope for anything not named worktree-*. Real work branches are
        named chore/…, so the two allowed halves added up to a silent loss."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        wt = tmp_path / "wt"
        git(["worktree", "add", str(wt), "-b", "chore/cleanup"], main_repo)
        head = commit_file(wt, "only-here.txt", "sole copy\n", "sole copy")

        blocked, err, _ = guard(
            f'git worktree remove "{wt}" && git branch -D chore/cleanup', main_repo
        )
        assert blocked
        assert "chore/cleanup" in err
        assert head[:7] in err

    def test_advisory_says_when_the_branch_is_the_only_reference(self, tmp_path):
        """The advisory is also an instruction. Telling the operator "the branch
        stays, delete it separately to finish the cleanup" is exactly wrong when
        that branch is the last ref reaching the commits."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        wt = tmp_path / "wt"
        git(["worktree", "add", str(wt), "-b", "chore/cleanup"], main_repo)
        head = commit_file(wt, "only-here.txt", "sole copy\n", "sole copy")

        blocked, _, warnings = guard(f'git worktree remove "{wt}"', main_repo)
        assert not blocked
        advisory = " ".join(warnings)
        assert "唯一引用" in advisory
        assert head[:7] in advisory

    def test_branch_delete_pair_cannot_alibi_each_other(self, tmp_path):
        """Two branches on the same tip vouched for each other: each probe
        excluded only its own ref, found the other still reaching the commits,
        and allowed both deletions. The exclusion set is now the union of every
        ref the command line destroys."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        git(["checkout", "-q", "-b", "worktree-wf_x"], main_repo)
        head = commit_file(main_repo, "only-here.txt", "sole copy\n", "sole copy")
        git(["branch", "worktree-wf_x-backup"], main_repo)
        git(["checkout", "-q", "master"], main_repo)

        # Deleting one is genuinely safe - the backup still holds the commit.
        blocked, _, _ = guard("git branch -D worktree-wf_x", main_repo)
        assert not blocked

        for cmd in (
            "git branch -D worktree-wf_x worktree-wf_x-backup",
            "git branch -D worktree-wf_x && git branch -D worktree-wf_x-backup",
            "git branch -D worktree-wf_x; git branch -D worktree-wf_x-backup",
        ):
            blocked, err, _ = guard(cmd, main_repo)
            assert blocked, f"{cmd!r} bypassed the guard"
            assert head[:7] in err

        # The premise, asserted rather than assumed: both deletions really do
        # leave the commit unreachable from every ref.
        git(["branch", "-D", "worktree-wf_x"], main_repo)
        git(["branch", "-D", "worktree-wf_x-backup"], main_repo)
        assert (
            git_out(["rev-list", head, "--not", "--branches", "--remotes", "--tags"], main_repo)
            != ""
        )

    def test_refname_exclusion_folds_case_and_unicode(self, tmp_path):
        """On a case-insensitive / normalizing filesystem the typed spelling and
        the stored spelling are the same ref, but string equality says otherwise -
        so the doomed ref stayed in the exclusion list, the orphan set came back
        empty for every branch, and the guard waved everything through."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        git(["checkout", "-q", "-b", "worktree-Wf_Case"], main_repo)
        head = commit_file(main_repo, "only-here.txt", "sole copy\n", "sole copy")
        git(["checkout", "-q", "master"], main_repo)

        determined, orphans = orphan_commits(
            str(main_repo),
            "refs/heads/worktree-Wf_Case",
            exclude_refs=("refs/heads/worktree-wf_case",),
        )
        assert determined is True
        assert orphans and orphans[0] == head[: len(orphans[0])]

        # End to end, only where the filesystem actually folds refnames.
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "refs/heads/worktree-wf_case"],
            cwd=str(main_repo),
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            pytest.skip("case-sensitive ref storage: the typed spelling is a different ref")
        blocked, err, _ = guard("git branch -D worktree-wf_case", main_repo)
        assert blocked
        assert head[:7] in err

    # -- multi-target commands ----------------------------------------------

    def test_second_teardown_target_is_assessed_too(self, tmp_path):
        """Only the first operand used to be examined, which made protection a
        function of operand order: dirty-first blocked, dirty-second passed."""
        main_repo, wts = repo_with_worktrees(tmp_path, {"wf_clean": False, "wf_dirty": True})
        clean, dirty = wts["wf_clean"], wts["wf_dirty"]
        for cmd in (
            f'git worktree remove --force "{clean}" && git worktree remove --force "{dirty}"',
            f'rm -rf "{clean}" "{dirty}"',
        ):
            blocked, err, _ = guard(cmd, main_repo)
            assert blocked, f"{cmd!r} bypassed the guard"
            assert "未提交" in err

    @pytest.mark.parametrize(
        "target",
        [".claude/worktrees", ".claude/worktrees/", ".claude/worktrees/*", "."],
    )
    def test_rm_rf_of_the_worktrees_container_blocks(self, tmp_path, target):
        """The recognizer required a path segment after .claude/worktrees/, so
        deleting the container itself - the exact command the CHANGELOG claims is
        covered - took every worktree with it, unexamined."""
        main_repo, _ = repo_with_worktrees(tmp_path, {"wf_a": False, "wf_b": True})
        blocked, err, _ = guard(f"rm -rf {target}", main_repo)
        assert blocked, f"rm -rf {target} bypassed the guard"
        assert "未提交" in err

    def test_rm_rf_with_a_variable_target_blocks(self, tmp_path):
        """`rm -rf "$WT_DIR"` cannot be resolved here, and an unresolvable target
        under the worktrees directory is precisely the dangerous case."""
        main_repo, _ = repo_with_worktrees(tmp_path, {"wf_a": True})
        blocked, err, _ = guard('rm -rf "$HOME/.claude/worktrees/wf_a"', main_repo)
        assert blocked
        assert "解析不出" in err

    @pytest.mark.parametrize(
        "cmd",
        [
            "find .claude/worktrees -mindepth 1 -maxdepth 1 -type d | xargs rm -rf",
            "find .claude/worktrees -mindepth 1 -maxdepth 1 -exec rm -rf {} +",
        ],
    )
    def test_rm_rf_fed_by_a_pipeline_blocks(self, tmp_path, cmd):
        """The target never appears as a token: it arrives through the pipe or as
        find's {} placeholder. Skipping what cannot be parsed is the same silent
        pass-through the flag filter used to produce."""
        main_repo, _ = repo_with_worktrees(tmp_path, {"wf_a": True})
        blocked, err, _ = guard(cmd, main_repo)
        assert blocked
        assert "解析不出" in err

    def test_rm_rf_of_a_worktree_outside_the_managed_directory_blocks(self, tmp_path):
        """Worktrees are not always parked under .claude/worktrees - the repo that
        motivated this guard keeps one in /tmp. `rm -rf` there destroys
        uncommitted work just as thoroughly, so recognition follows the linked
        worktree's own signature (.git is a file, not a directory)."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        wt = tmp_path / "elsewhere" / "push1"
        git(["worktree", "add", str(wt), "-b", "chore/snapshot"], main_repo)
        (wt / "scratch.txt").write_text("never committed anywhere\n")
        blocked, err, _ = guard(f'rm -rf "{wt}"', main_repo)
        assert blocked
        assert "未提交" in err

    def test_unrelated_rm_alongside_a_worktree_mention_is_not_blocked(self, tmp_path):
        """The counterweight: an explicit, unrelated target is parsed and found
        harmless even when the same line mentions the worktrees directory."""
        main_repo, _ = repo_with_worktrees(tmp_path, {"wf_a": True})
        (main_repo / "dist").mkdir()
        blocked, _, _ = guard("ls .claude/worktrees && rm -rf dist", main_repo)
        assert not blocked

    # -- probe failure must never read as "nothing found" -------------------

    def test_uninspectable_worktree_directory_blocks_rm_rf(self, tmp_path):
        """After `git worktree prune` the admin entry is gone, `git status` fails
        and the old code returned "nothing to say" - but the files, including
        uncommitted ones, are still on disk and rm -rf does not complain. The
        "git will report the right error" argument only holds for git's own
        commands."""
        main_repo, wts = repo_with_worktrees(tmp_path, {"wf_stale": True})
        shutil.rmtree(main_repo / ".git" / "worktrees" / "wf_stale")
        blocked, err, _ = guard(f'rm -rf "{wts["wf_stale"]}"', main_repo)
        assert blocked
        assert "无法检查" in err

    def test_plain_directory_without_git_state_is_not_blocked(self, tmp_path):
        """The one place silence is still right: nothing git-related to lose."""
        base = tmp_path / "notarepo"
        leftover = base / ".claude" / "worktrees" / "leftover"
        leftover.mkdir(parents=True)
        (leftover / "note.txt").write_text("just a directory\n")
        blocked, _, _ = guard(f'rm -rf "{leftover}"', base)
        assert not blocked

    def test_empty_leftover_directory_is_not_blocked(self, tmp_path):
        """The status probe asks about the target, not about the repo that
        happens to contain it: an empty leftover directory must not inherit the
        main checkout's unrelated edits and become unremovable."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        leftover = main_repo / ".claude" / "worktrees" / "leftover"
        leftover.mkdir(parents=True)
        (main_repo / "unrelated-edit.txt").write_text("main checkout is dirty\n")
        blocked, _, _ = guard(f'rm -rf "{leftover}"', main_repo)
        assert not blocked

    def test_untracked_content_in_the_target_blocks(self, tmp_path):
        """...but content that only exists inside the target still blocks, even
        when the target is not a registered worktree."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        leftover = main_repo / ".claude" / "worktrees" / "leftover"
        leftover.mkdir(parents=True)
        (leftover / "note.txt").write_text("only copy of this note\n")
        blocked, err, _ = guard(f'rm -rf "{leftover}"', main_repo)
        assert blocked
        assert "未提交" in err

    def test_status_probe_failure_blocks_teardown(self, tmp_path):
        """A worktree whose status read times out is not a clean worktree."""
        wt = build_worktree_scenario(tmp_path, "clean_landed")

        def answer(args, cwd, real, **kwargs):
            return (DID_NOT_RUN, "") if "status" in args else real(args, cwd, **kwargs)

        with git_answered_by(answer):
            blocked, err, _ = guard(f'git worktree remove "{wt}"', tmp_path / "main")
        assert blocked
        assert "探测失败" in err

    def test_unavailable_git_blocks_ref_deletion(self, tmp_path):
        """The git runner used to collapse "git is not on PATH" and "this is
        not a repository" into the same value, and the branch path read that as
        permission to continue."""
        repo = self._repo_with_orphan_branch(tmp_path)
        with patch.object(Look, "git", return_value=(DID_NOT_RUN, "")):
            blocked, err, _ = guard("git branch -D worktree-risky", repo)
        assert blocked
        assert "探测" in err

    def test_broken_object_store_makes_the_probe_undetermined(self, tmp_path):
        """The only real false-ALLOW channel left in orphan_commits is rev-list
        exiting non-zero being read as "no orphans". Reachable for real: an
        unreadable parent object makes for-each-ref and rev-parse succeed while
        rev-list fails (measured: fatal: bad object, rc 128)."""
        repo = self._repo_with_orphan_branch(tmp_path)
        parent = git_out(["rev-parse", "refs/heads/worktree-risky^"], repo)
        obj = pathlib.Path(repo) / ".git" / "objects" / parent[:2] / parent[2:]
        os.chmod(obj, 0o600)
        obj.unlink()

        determined, orphans = orphan_commits(
            str(repo), "refs/heads/worktree-risky", exclude_refs=("refs/heads/worktree-risky",)
        )
        assert determined is False
        assert orphans == []

        blocked, err, _ = guard("git branch -D worktree-risky", repo)
        assert blocked
        assert "探测失败" in err

    # -- content git was never asked to hold --------------------------------

    def test_ignored_unrecoverable_files_block_teardown(self, tmp_path):
        """`git status --porcelain` hides ignored files, so a worktree whose only
        unique content was .env / data/ read as clean. Those files are in no
        commit and on no remote: a teardown is the only way to lose them."""
        main_repo, wts = repo_with_worktrees(tmp_path, {"wf_env": False})
        wt = wts["wf_env"]
        (wt / ".gitignore").write_text(".env\ndata/\n__pycache__/\n")
        git(["add", ".gitignore"], wt)
        git(["commit", "-m", "ignore rules"], wt)
        (wt / ".env").write_text("TOKEN=local-only\n")
        (wt / "data").mkdir()
        (wt / "data" / "local.db").write_text("local database\n")

        blocked, err, _ = guard(f'rm -rf "{wt}"', main_repo)
        assert blocked
        assert ".env" in err

        blocked, err, _ = guard(f'git worktree remove "{wt}"', main_repo)
        assert blocked
        assert ".env" in err

    def test_regenerable_ignored_noise_does_not_block(self, tmp_path):
        """The counterweight: caches and build output are not work. Blocking on
        __pycache__ would make the guard fire on every worktree that ever ran
        the test suite, and a guard that always fires stops being read."""
        main_repo, wts = repo_with_worktrees(tmp_path, {"wf_cache": False})
        wt = wts["wf_cache"]
        (wt / ".gitignore").write_text("__pycache__/\n*.log\n")
        git(["add", ".gitignore"], wt)
        git(["commit", "-m", "ignore rules"], wt)
        (wt / "__pycache__").mkdir()
        (wt / "__pycache__" / "mod.cpython-312.pyc").write_text("cache\n")
        (wt / "run.log").write_text("log output\n")

        blocked, _, warnings = guard(f'rm -rf "{wt}"', main_repo)
        assert not blocked
        assert any("不会删除" in w for w in warnings)

    # -- "the branch survives" only holds for a linked worktree -------------

    def test_self_contained_repo_under_worktrees_blocks(self, tmp_path):
        """A clone keeps its refs inside the directory being deleted, so the
        advisory "the branch stays, commits are still reachable" was not just
        useless there - it was false."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        clone = main_repo / ".claude" / "worktrees" / "wf_clone"
        clone.parent.mkdir(parents=True, exist_ok=True)
        git(["clone", "-q", str(main_repo), str(clone)], tmp_path)
        git(["config", "user.email", "test@example.com"], clone)
        git(["config", "user.name", "Test"], clone)
        git(["checkout", "-q", "-b", "worktree-clonework"], clone)
        head = commit_file(clone, "only-here.txt", "sole copy\n", "sole copy")

        blocked, err, _ = guard(f'rm -rf "{clone}"', main_repo)
        assert blocked
        assert "独立仓库" in err
        assert head[:7] in err

    def test_self_contained_repo_fully_on_its_remote_is_removable(self, tmp_path):
        """Not an excuse to block every clone: when a remote-tracking ref already
        reaches everything, the copy outlives the directory."""
        main_repo = tmp_path / "main"
        init_repo(main_repo)
        clone = main_repo / ".claude" / "worktrees" / "wf_clone"
        clone.parent.mkdir(parents=True, exist_ok=True)
        git(["clone", "-q", str(main_repo), str(clone)], tmp_path)

        blocked, _, _ = guard(f'rm -rf "{clone}"', main_repo)
        assert not blocked

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _repo_with_orphan_branch(tmp_path) -> pathlib.Path:
        """Repo whose branch `worktree-risky` is the only ref reaching its tip."""
        repo = tmp_path / "main"
        init_repo(repo)
        git(["checkout", "-q", "-b", "worktree-risky"], repo)
        commit_file(repo, "only-here.txt", "sole copy\n", "sole copy")
        git(["checkout", "-q", "master"], repo)
        return repo
