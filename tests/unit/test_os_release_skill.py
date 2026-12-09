"""The release checklist names the objects frozen at steps 7 and 8 in every step after them.

Between the commit and the public push a full run on a test machine is made, a tag
is cut and the user pushes, often from other shells and while other commits land; a
command that says HEAD, a branch name or a local tag name there can push, check or
tag a different object. The full CI matrix runs on the public push, and the
after-release check reads its verdict for the frozen commit. The tag message is the
public Release title: the tag-triggered Release workflow creates the entry, and
step 10 reads that run and the entry. What the script checks on this machine (the
title preview, the entry) runs in the frozen worktree, after checking that it and the
local tag are still the frozen objects.

Two rules are defined once and cited by the steps: what goes public (step 5, rescanned
before the push) and who runs what (the table at the top, transcribed from the authorization
registry with each entry's id: the release's writes to GitHub are the user's; the private
repository's ci/** branch and the local update are the Leader's).
"""

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / ".claude" / "skills" / "os-release" / "SKILL.md"
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = 'python3 "$WT/scripts/release_notes.py"'
# The worktree is still the frozen commit, unchanged (a git error fails it too), and the
# local tag is the frozen tag object.
FROZEN = [
    'test "$(git -C "$WT" rev-parse HEAD)" = "$SHA"',
    'STATUS=$(git -C "$WT" status --porcelain --untracked-files=all)',
    'test -z "$STATUS"',
    'test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG"',
]
PUSHES = [
    'git push origin "${SHA}:refs/heads/master"',
    'git push origin "${TAG}:refs/tags/v<x.y.z>"',
    'git push public "${SHA}:refs/heads/master"',
    'git push public "${TAG}:refs/tags/v<x.y.z>"',
]
REMOTE_CHECK = ('for remote in origin public; do git ls-remote "$remote" refs/heads/master '
                '"refs/tags/v<x.y.z>" "refs/tags/v<x.y.z>^{}"; done')
# The writes to GitHub that stay the user's: every push but the private repository's ci/** branch,
# the Release entry, reruns. The ci/** push and the local update are the Leader's (registry
# f80b123c, b93b0fef).
USER_ONLY = re.compile(r'git push (?!origin "\$\{SHA\}:refs/heads/ci/)|gh release (?:create|edit)|gh run rerun'
                       r"|gh workflow run")
USER_BLOCK = "# 由用户执行（见执行分工）"
LEADER_BLOCK = "# Leader 执行（见执行分工）"
# The registry entries the table transcribes (task cd7928c5).
REGISTRY = ("cd7928c5", "5166c8c0", "459d1d27", "f80b123c", "e0a26315", "a5fec509", "b93b0fef")


def _section(step: str) -> str:
    text = SKILL.read_text(encoding="utf-8")
    section = re.search(rf"^## {re.escape(step)}\. .*?(?=^## )", text, re.M | re.S)
    assert section, f"step {step} is missing"
    return section.group(0)


def _blocks(step: str) -> list[str]:
    return re.findall(r"```bash\n(.*?)```", _section(step), re.S)


def _lines(*steps: str) -> list[str]:
    """Logical lines of the bash blocks under the given step headings: comments
    dropped, backslash continuations joined."""
    lines = []
    for step in steps:
        for block in _blocks(step):
            for line in re.sub(r"\\\n\s*", " ", block).splitlines():
                line = line.split(" # ")[0].strip()
                if line and not line.startswith("#"):
                    lines.append(line)
    return lines


def _chain(line: str) -> list[str]:
    return [part.strip() for part in line.split("&&") if part.strip()]


def _commands(*steps: str) -> list[str]:
    """The commands of those lines, a chain split at each &&."""
    return [part for line in _lines(*steps) for part in _chain(line)]


def _script_chains(step: str) -> list[list[str]]:
    """Every chain of that step that runs the release notes script."""
    return [_chain(line) for line in _lines(step) if "release_notes.py" in line]


def _master_push_workflows() -> set[str]:
    names = set()
    for path in WORKFLOWS.glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = workflow.get("on", workflow.get(True)) or {}
        push = triggers.get("push") if isinstance(triggers, dict) else None
        if isinstance(push, dict) and "master" in push.get("branches", []):
            names.add(workflow["name"])
    return names


# ── rule one: what goes public ─────────────────────────────────────────


def test_the_scan_before_the_commit_covers_merges_and_files_not_yet_tracked():
    """Merge commits get no patch from git log -p unless asked; a new file nobody has added
    is in neither git diff nor the history. Its path is listed on its own (an empty file
    prints no line), and -- keeps a name that starts with "-" from being read as an option."""
    commands = _commands("5")
    assert any(c.startswith("git log -p --diff-merges=separate") and "$PREV..HEAD" in c for c in commands)
    assert "git ls-files --others --exclude-standard" in commands
    assert "git ls-files -z --others --exclude-standard | xargs -0 -r grep -Hn '' --" in commands


def test_the_rescan_before_the_push_covers_merges_and_the_frozen_tag_message():
    lines = _lines("9")
    push = next(i for i, line in enumerate(lines) if line.startswith("git push"))
    rescan = lines[:push]
    assert 'git log -p --diff-merges=separate --format=\'%h %B\' "$PREV..$SHA"' in rescan
    assert 'git diff --name-status "$PREV..$SHA"' in rescan
    assert 'git cat-file tag "$TAG"' in rescan


# ── rule two: who runs what, as the registry says ──────────────────────


def test_who_runs_what_is_transcribed_from_the_registry_with_its_ids():
    """The table only retells the authorization registry, each line with the entry it cites,
    so a change of who may do what is made once, in the registry (ruling of 2026-12-08, item 12)."""
    section = re.search(r"^## 执行分工.*?(?=^---)", SKILL.read_text(encoding="utf-8"), re.M | re.S).group(0)
    assert [entry for entry in REGISTRY if entry not in section] == []
    assert "凡是会写 GitHub 的动作，一律由用户执行" not in section


def test_every_write_in_steps_7b_to_12_is_marked_with_who_runs_it():
    """A bash block that holds a write the user keeps opens with the user marker, the ci/**
    push opens with the Leader marker; a prose line or table row that names a user's write says
    so. Step 12, the closing reconciliation, only reads."""
    for step in ("7b", "8", "9", "10", "11", "12"):
        for block in _blocks(step):
            if USER_ONLY.search(block):
                assert block.startswith(USER_BLOCK + "\n"), (step, block)
            if CI_PUSH in block:
                assert block.startswith(LEADER_BLOCK + "\n"), (step, block)
        prose = re.sub(r"```.*?```", "", _section(step), flags=re.S)
        for line in prose.splitlines():
            if USER_ONLY.search(line):
                assert "用户" in line, (step, line)


# ── the frozen objects ─────────────────────────────────────────────────


# The private repository's branch whose push runs the full matrix (ci.yml), before the tag.
CI_BRANCH = "ci/v<x.y.z>"
CI_PUSH = f'git push origin "${{SHA}}:refs/heads/{CI_BRANCH}"'


def test_7b_is_a_full_run_of_the_frozen_commit_and_pushes_only_the_ci_branch():
    """Since 2026-12-03 (task b30989d3) the gate before the tag is a full run of the
    frozen commit in a clean worktree. No release branch is pushed; the one push is the ci/**
    branch of a release that cannot be undone."""
    section = _section("7b")
    assert 'git worktree add --detach .worktrees/release-check "$SHA"' in section
    assert "python3 -m pytest tests/ -n auto --dist loadfile" in section
    assert [command for command in _commands("7b") if "git push" in command] == [CI_PUSH]


def test_a_release_that_cannot_be_undone_waits_for_the_full_matrix_of_the_frozen_commit():
    """2026-12-04 (task 0a3d8107): a release with a local change that cannot be undone pushes the
    frozen commit to a ci/** branch of the private repository first, whose push runs the full
    matrix, and reads that run's verdict for the frozen commit. Only such a release does."""
    section = _section("7b")
    assert "无法撤销的本地数据迁移、配置覆盖或安装破坏" in section and "不含这类改动的发版" in section
    commands = _commands("7b")
    assert any("REPO=$(git remote get-url origin)" in command for command in commands), commands
    query = next(command for command in commands if command.startswith("gh run list"))
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    assert all(part in query for part in (f"-b {CI_BRANCH}", '-c "$SHA"', "-e push", f'-w "{ci["name"]}"')), query
    assert "ci/**" in ci.get("on", ci.get(True))["push"]["branches"]


def test_the_tag_waits_for_the_release_condition_step_7b_defines():
    """Step 7b says once what lets the tag go ahead: the full run passed and, with a change that
    cannot be undone, the ci/** full matrix all green; step 8 cites it instead of restating it."""
    condition = re.search(r"\*\*放行条件\*\*：(.*?)\n\n", _section("7b"), re.S).group(1)
    assert "全量通过" in condition and "ci/**" in condition and "全绿" in condition, condition
    assert SKILL.read_text(encoding="utf-8").count("放行条件**") == 1
    assert "第 7b 步的放行条件" in _section("8")
    publish = next(line for line in _section("7b").splitlines() if line.startswith("2. **发版**"))
    assert "「放行条件」" in publish and "第 9 步的私有仓推送" in publish, publish


def test_nothing_names_head_but_the_check_of_the_frozen_worktree():
    commands = _commands("7b", "8", "9", "10")
    assert {command for command in commands if "HEAD" in command} <= {FROZEN[0]}


def test_tag_is_made_frozen_and_checked_in_one_chain():
    """Making the annotated tag, freezing its object and checking it are one &&
    chain: a failed git tag -a (a lightweight tag of that name exists) stops it
    before a commit SHA can be frozen as the tag, and the frozen object must be
    a tag object that points at the frozen commit. Its message is the public
    Release title."""
    chain = next(_chain(line) for line in _lines("8") if "git tag -a" in line)
    assert chain == [
        'git tag -a v<x.y.z> "$SHA" -m "v<x.y.z> - <英文副标>"',
        'TAG=$(git rev-parse "refs/tags/v<x.y.z>")',
        'test "$(git cat-file -t "$TAG")" = tag',
        'test "$(git rev-parse "$TAG^{commit}")" = "$SHA"',
        'echo "TAG=$TAG"',
    ]


def test_the_title_is_previewed_on_the_frozen_objects_before_anything_is_pushed():
    """The Release workflow takes its title from the tag message and a pushed v* tag
    cannot be moved, so step 8 runs the workflow's own title rule, on the frozen commit
    and the frozen tag object."""
    assert _script_chains("8") == [[*FROZEN, f"{SCRIPT} <x.y.z> --title-from-tag"]]
    lines = _lines("8")
    preview = next(i for i, line in enumerate(lines) if "release_notes.py" in line)
    assert preview > next(i for i, line in enumerate(lines) if "git tag -a" in line)


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash and git")
@pytest.mark.parametrize(
    ("state", "passes"),
    [
        pytest.param("clean", True, id="clean"),
        pytest.param("untracked", False, id="untracked-file-in-a-new-folder"),
        pytest.param("status-fails", False, id="git-status-fails"),
    ],
)
def test_the_frozen_check_as_written_stops_on_a_change_or_a_git_error(tmp_path, state, passes):
    """The checks of step 8 as the checklist writes them, run by bash on a real repository:
    a file in a new folder counts as a change, and a git status that fails (an unreadable
    index) stops the chain instead of reading as "no changes"."""
    checks = _script_chains("8")[0][:-1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    repo = tmp_path / "wt"

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    repo.mkdir()
    git("init", "-q")
    (repo / "f").write_text("x", encoding="utf-8")
    git("add", "f")
    git("commit", "-q", "-m", "c")
    git("tag", "-a", "v<x.y.z>", "-m", "t")
    sha, tag = git("rev-parse", "HEAD"), git("rev-parse", "refs/tags/v<x.y.z>")
    if state == "untracked":
        (repo / "new" / "deeper").mkdir(parents=True)
        (repo / "new" / "deeper" / "g").write_text("y", encoding="utf-8")
    if state == "status-fails":
        env["GIT_INDEX_FILE"] = os.devnull
    script = f'SHA={sha}; TAG={tag}; WT="{repo}"\n' + " && ".join(checks)
    run = subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert (run.returncode == 0) is passes, run.stderr


# ── step 9: the push and the remote check ──────────────────────────────


def test_step_9_pushes_private_first_in_one_chain_and_nothing_else_pushes():
    """Only step 9 pushes the release, in one && chain: a failed push stops everything after
    it, the public master only goes up after the private tag, and the public tag last."""
    lines = _lines("9")
    push = next(i for i, line in enumerate(lines) if line.startswith("git push"))
    assert _chain(lines[push]) == PUSHES
    assert [command for command in _commands("7b", "8", "9", "10", "11", "12") if "git push" in command] == [
        CI_PUSH, *PUSHES]


def test_no_variable_in_the_checklist_is_followed_by_a_colon_unbraced():
    """zsh reads "$SHA:r" as the :r modifier; "${SHA}:" is the same in both shells. Continuations joined first."""
    assert re.findall(r"\$\w+:", SKILL.read_text(encoding="utf-8").replace("\\\n", "")) == []


@pytest.mark.parametrize("shell", [["bash", "--norc", "--noprofile", "-c"], ["zsh", "-f", "-c"]],
                         ids=["bash", "zsh"])
def test_the_push_refspecs_expand_to_the_frozen_objects_in_bash_and_zsh(shell):
    """Step 9's chain as written, git replaced by an echo: each refspec is the frozen object, then the ref."""
    if shutil.which(shell[0]) is None:
        pytest.skip(f"{shell[0]} is not installed")
    sha, tag = "7db925ae2ecd6d87c4b43a87b0135b69e345e8cf", "0123456789abcdef0123456789abcdef01234567"
    chain = _chain(next(line for line in _lines("9") if line.startswith("git push")))
    script = f"SHA={sha}; TAG={tag}\ngit() {{ printf '%s\\n' \"$*\"; }}\n" + " && ".join(chain)
    run = subprocess.run([*shell, script], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        f"push origin {sha}:refs/heads/master", f"push origin {tag}:refs/tags/v<x.y.z>",
        f"push public {sha}:refs/heads/master", f"push public {tag}:refs/tags/v<x.y.z>",
    ]


def test_both_remotes_are_checked_for_master_the_tag_and_its_commit():
    """The whole loop as written: both remotes, each for the three refs, nothing that
    leaves it early."""
    loop = next(line for line in _lines("9") if "git ls-remote" in line)
    assert loop == REMOTE_CHECK
    refs = shlex.split(re.search(r'git ls-remote "\$remote" ([^;]*);', loop).group(1))
    assert refs == ["refs/heads/master", "refs/tags/v<x.y.z>", "refs/tags/v<x.y.z>^{}"]


# ── steps 10 and 11: read, then the user writes ────────────────────────


def test_the_release_entry_is_read_from_the_workflow_that_creates_it():
    """Step 10 reads the run of the tag-triggered Release workflow for the frozen commit,
    then the entry itself from the frozen worktree. No Leader command there writes."""
    commands = _commands("10")
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    query = next(command for command in commands if command.startswith("gh run list"))
    assert all(part in query for part in (f"-w {release['name']}", "-b v<x.y.z>", '-c "$SHA"', "-e push")), query
    assert _script_chains("10") == [
        [*FROZEN, f"{SCRIPT} --check <x.y.z>"],
        [*FROZEN, f"{SCRIPT} <x.y.z> --title-from-tag"],
    ]
    assert [c for c in _commands("10") if USER_ONLY.search(c)] == []


def test_ci_is_read_for_the_frozen_sha_one_workflow_at_a_time():
    """Since 2026-12-03 (task b30989d3) the release gate is the public push: step 11
    reads that run's verdict, every master-push workflow on its own. The entry was
    checked at step 10."""
    assert any('REPO=$(git remote get-url public)' in line for line in _lines("11")), _lines("11")
    queries = [command for command in _commands("11") if command.startswith("gh run list")]
    workflows = [re.search(r'-w ("[^"]+"|\S+)', query) for query in queries]
    assert queries and all(workflows), queries
    queried = {workflow.group(1).strip('"') for workflow in workflows}
    assert queried == _master_push_workflows()
    for query in queries:
        assert all(flag in query for flag in ('-b master', '-c "$SHA"', '-e push')), query
    assert [command for command in _commands("11") if "release_notes.py" in command] == []
