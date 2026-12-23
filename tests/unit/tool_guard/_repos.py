"""Throwaway repositories, worktrees and branches the guards are tried on."""

from __future__ import annotations

import subprocess


def git(args: list[str], cwd) -> None:
    subprocess.run(["git"] + args, cwd=str(cwd), check=True, capture_output=True, text=True)


def git_out(args: list[str], cwd) -> str:
    return subprocess.run(
        ["git"] + args, cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repo(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(["init", "-b", "master"], path)
    git(["config", "user.email", "test@example.com"], path)
    git(["config", "user.name", "Test"], path)
    (path / "README.md").write_text("hello\n")
    git(["add", "README.md"], path)
    git(["commit", "-m", "initial"], path)


def commit_file(repo, name: str, body: str, msg: str) -> str:
    (repo / name).write_text(body)
    git(["add", name], repo)
    git(["commit", "-m", msg], repo)
    return git_out(["rev-parse", "HEAD"], repo)


def build_long_lived_parent_worktree(
    tmp_path, parent_commits: int = 5, own_commits: int = 1
) -> str:
    """Worktree branched off a LONG-LIVED parent branch, not off master.

    Reproduces the 2026-08-14 false-block measured on a real work repo:
    development sits on a long-lived feature branch ~1090 commits ahead of
    master, so a chore branch cut from it carries ~810 commits that are "not
    landed on master" while at most one of them is its own work. Any criterion
    phrased as "how far is this from the default branch" reports the whole parent
    branch as work at risk and hard-blocks a routine cleanup. The commits are in
    no danger at all: they are reachable from the parent branch ref.

    Layout: master (1 commit) <- feature/long-base (+parent_commits)
            <- worktree-scenario (+1 own commit), worktree clean.
    """
    main_repo = tmp_path / "main"
    init_repo(main_repo)
    git(["checkout", "-b", "feature/long-base"], main_repo)
    for i in range(parent_commits):
        commit_file(main_repo, f"base{i}.txt", f"parent work {i}\n", f"parent commit {i}")
    git(["checkout", "master"], main_repo)  # master deliberately left behind

    wt_path = tmp_path / "wt"
    git(
        ["worktree", "add", str(wt_path), "-b", "worktree-scenario", "feature/long-base"],
        main_repo,
    )
    for i in range(own_commits):
        commit_file(wt_path, f"own{i}.txt", f"own work {i}\n", f"own commit {i}")
    return str(wt_path)


def build_detached_worktree(tmp_path, kind: str) -> tuple[str, str]:
    """Worktree with a DETACHED HEAD. Returns (worktree_path, head_sha).

    kind:
      - "orphan": a commit made in detached state, reachable from no ref at all.
        Removing this worktree really does orphan it (verified by hand: after
        `git worktree remove` the sha disappears from `git rev-list --all`).
      - "contained": detached at master's tip, so every reachable commit is also
        reachable from refs/heads/master - nothing to lose.
    """
    main_repo = tmp_path / "main"
    init_repo(main_repo)
    wt_path = tmp_path / "wt"
    git(["worktree", "add", "--detach", str(wt_path), "master"], main_repo)
    if kind == "orphan":
        head = commit_file(wt_path, "detached.txt", "only here\n", "detached-state commit")
    elif kind == "contained":
        head = git_out(["rev-parse", "HEAD"], wt_path)
    else:
        raise ValueError(f"unknown detached kind: {kind}")
    return str(wt_path), head


def build_worktree_scenario(tmp_path, scenario: str) -> str:
    """Build a real, throwaway git repo + one worktree on branch 'worktree-scenario'.

    Returns the worktree's absolute path. Scenarios:
      - "clean_landed": worktree HEAD == master, nothing to lose (must be removable).
      - "dirty": uncommitted change in the worktree (must hard-block regardless of
        ancestry).
      - "local_unlanded": one commit ahead of master, no upstream configured (must
        hard-block).
      - "pushed_unmerged": one commit ahead of master, pushed to a configured
        upstream (must warn, not hard-block - content is recoverable from the remote).
      - "local_merged_unpushed": the branch was merged into local master with a real
        merge commit (--no-ff, not a fast-forward), but nothing was pushed and
        origin/master is deliberately left stale/behind. Reproduces the 2026-07
        false-block incident (task 1c97d7d9): a batch-push workflow lands work by
        merging locally long before origin catches up, so landed-ness must be judged
        against local master, not origin/master. Must be allowed.
      - "reproduced_all_on_master": the branch's one commit is never merged (no
        ancestor relationship at all), but the identical file diff is independently
        reproduced on master via a separate, differently-shaped commit -- same
        patch-id, different hash. Historical sample from task a1b6a1bf
        (wf_a69e7d46-a66-2). Must be allowed.
      - "reproduced_some_on_master": two commits ahead of master; one is
        independently reproduced on master, the other is genuinely new and never
        reproduced anywhere. Historical sample from task a1b6a1bf
        (wf_a69e7d46-a66-1: 6 commits matched, 1 didn't) - which the pre-2026-08-14
        patch-id criterion hard-blocked. Must be allowed now: the branch ref keeps
        every one of those commits reachable, so a worktree removal cannot lose
        them either way.
    """
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    git(["init", "-b", "master"], main_repo)
    git(["config", "user.email", "test@example.com"], main_repo)
    git(["config", "user.name", "Test"], main_repo)
    (main_repo / "README.md").write_text("hello\n")
    git(["add", "README.md"], main_repo)
    git(["commit", "-m", "initial"], main_repo)

    wt_path = tmp_path / "wt"
    git(["worktree", "add", str(wt_path), "-b", "worktree-scenario"], main_repo)

    if scenario == "clean_landed":
        pass
    elif scenario == "dirty":
        (wt_path / "README.md").write_text("changed but not committed\n")
    elif scenario == "local_unlanded":
        (wt_path / "extra.txt").write_text("local only\n")
        git(["add", "extra.txt"], wt_path)
        git(["commit", "-m", "local unlanded work"], wt_path)
    elif scenario == "pushed_unmerged":
        remote_repo = tmp_path / "remote.git"
        git(["init", "--bare", "-b", "master", str(remote_repo)], tmp_path)
        git(["remote", "add", "origin", str(remote_repo)], main_repo)
        git(["push", "origin", "master"], main_repo)
        (wt_path / "extra.txt").write_text("pushed work\n")
        git(["add", "extra.txt"], wt_path)
        git(["commit", "-m", "pushed but unmerged"], wt_path)
        git(["push", "-u", "origin", "worktree-scenario"], wt_path)
    elif scenario == "local_merged_unpushed":
        remote_repo = tmp_path / "remote.git"
        git(["init", "--bare", "-b", "master", str(remote_repo)], tmp_path)
        git(["remote", "add", "origin", str(remote_repo)], main_repo)
        git(["push", "origin", "master"], main_repo)  # origin/master now exists...

        (wt_path / "extra.txt").write_text("work to be merged\n")
        git(["add", "extra.txt"], wt_path)
        git(["commit", "-m", "work to be merged"], wt_path)
        # ...and stays stale: master diverges further, locally, after this push.
        (main_repo / "other.txt").write_text("unrelated master-side work\n")
        git(["add", "other.txt"], main_repo)
        git(["commit", "-m", "unrelated master work"], main_repo)
        # Real merge commit, not a fast-forward, mirroring the actual incident
        # (merge df446cb landing branch tip aae63ff).
        git(["merge", "--no-ff", "worktree-scenario", "-m", "merge worktree-scenario"], main_repo)
        # Deliberately never pushed: origin/master is left behind on purpose.
    elif scenario == "reproduced_all_on_master":
        (wt_path / "extra.txt").write_text("reproduced content\n")
        git(["add", "extra.txt"], wt_path)
        git(["commit", "-m", "worktree-side commit"], wt_path)
        # Independently reproduce the identical file content on master via a
        # separate, differently-shaped commit (different hash, same patch-id) --
        # mirrors a squash/rebase-elsewhere landing that never makes HEAD a
        # literal ancestor of master.
        (main_repo / "extra.txt").write_text("reproduced content\n")
        git(["add", "extra.txt"], main_repo)
        git(["commit", "-m", "master-side reproduction of the same change"], main_repo)
    elif scenario == "reproduced_some_on_master":
        (wt_path / "landed.txt").write_text("this one gets reproduced\n")
        git(["add", "landed.txt"], wt_path)
        git(["commit", "-m", "commit A: will be patch-id matched"], wt_path)
        (wt_path / "unlanded.txt").write_text("this one never lands anywhere else\n")
        git(["add", "unlanded.txt"], wt_path)
        git(["commit", "-m", "commit B: genuinely new, unmatched"], wt_path)
        # Reproduce only commit A's content on master; commit B stays unmatched.
        (main_repo / "landed.txt").write_text("this one gets reproduced\n")
        git(["add", "landed.txt"], main_repo)
        git(["commit", "-m", "master-side reproduction of commit A only"], main_repo)
    else:
        raise ValueError(f"unknown scenario: {scenario}")

    return str(wt_path)

def repo_with_worktrees(tmp_path, layout: dict[str, bool]):
    """Repo whose worktrees live under .claude/worktrees/, the real OS layout.

    `layout` maps worktree name -> whether it carries uncommitted work.
    Returns (main repo path, {name: worktree path}).
    """
    main_repo = tmp_path / "main"
    init_repo(main_repo)
    worktrees = {}
    for name, dirty in layout.items():
        wt = main_repo / ".claude" / "worktrees" / name
        git(["worktree", "add", str(wt), "-b", f"worktree-{name}"], main_repo)
        if dirty:
            (wt / "scratch.txt").write_text("never committed anywhere\n")
        worktrees[name] = wt
    return main_repo, worktrees

def seed_ownership_repo(tmp_path):
    """main repo on `feature/claimed`, plus a linked worktree on `my-own-branch`.

    Returns (main_toplevel, main, wt_path). The caller seeds a claim under
    main_toplevel to simulate another session owning the main checkout's branch.
    """
    main = tmp_path / "main"
    init_repo(main)
    git(["checkout", "-b", "feature/claimed"], main)
    wt = tmp_path / "wt"
    git(["worktree", "add", "-b", "my-own-branch", str(wt)], main)
    toplevel = git_out(["rev-parse", "--show-toplevel"], main)
    return toplevel, main, wt
