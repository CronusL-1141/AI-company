"""The release checklist (.claude/skills/os-release/): a body of named steps and four appendices.

The body (SKILL.md) holds every step in the order it is done, each with one command, one pass
criterion and a pointer into an appendix; the appendices hold the judgments, the conditional
modules, the failures and the reasons. Steps are cited by name (tests/unit/test_release_step_names.py).

What is pinned here, because each was once broken or nearly so:
- who runs what is only transcribed from the authorization registry (task cd7928c5), with each
  entry's id, and every write to GitHub the maintainer keeps is marked as theirs;
- the public surface is defined once, in the six kinds the scan script reads, and is scanned in
  the rehearsal (both drafts, the worktree's untracked files) and again on the frozen objects;
- nothing irreversible happens before the rehearsal, the full matrix on the public test
  repository and the one approval, which the tag step cites as the release condition;
- after the freeze no command names HEAD or a branch; the tag, push and remote-check commands are
  generated from the state file (scripts/release_commands.py): an annotated tag made, frozen and
  checked in one chain, four pushes private first in one chain, braced refspecs that expand the
  same in bash and zsh, both remotes read for three refs;
- the title is previewed, and the Release entry checked, only on a worktree still at the frozen
  commit, unchanged, with the frozen tag; the entry and the CI verdicts are read from the
  workflows that produce them, every master-push workflow on its own.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKLIST = ROOT / ".claude" / "skills" / "os-release"
FILES = ("SKILL.md", "judgments.md", "conditional.md", "failures.md", "rationale.md")
APPENDICES = FILES[1:]
WORKFLOWS = ROOT / ".github" / "workflows"
COMMANDS = ROOT / "scripts" / "release_commands.py"
SCRIPT = 'python3 "$WT/scripts/release_notes.py"'
# The worktree is still the frozen commit, unchanged (a git error fails it too), and the
# local tag is the frozen tag object.
FROZEN = [
    'test "$(git -C "$WT" rev-parse HEAD)" = "$SHA"',
    'STATUS=$(git -C "$WT" status --porcelain --untracked-files=all)',
    'test -z "$STATUS"',
    'test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG"',
]
FREEZE = 'git -C <发版工作树> rev-parse HEAD "HEAD^{tree}"'
SHA, TAG = "7db925ae2ecd6d87c4b43a87b0135b69e345e8cf", "0123456789abcdef0123456789abcdef01234567"
STATE = {"version": "<x.y.z>", "previous": "v<上一版>", "title": "v<x.y.z> - Subtitle", "sha": SHA,
         "tag_object": TAG}
PUSHES = [
    'git push origin "${SHA}:refs/heads/master"',
    'git push origin "${TAG}:refs/tags/v<x.y.z>"',
    'git push public "${SHA}:refs/heads/master"',
    'git push public "${TAG}:refs/tags/v<x.y.z>"',
]
TEST_PUSH = 'git -C .worktrees/release-<x.y.z>/clone push <测试仓地址> "${SHA}:refs/heads/ci/v<x.y.z>"'
TEST_DELETE = "git -C .worktrees/release-<x.y.z>/clone push <测试仓地址> --delete ci/v<x.y.z>"
# The writes to GitHub that stay the maintainer's: the release pushes, the Release entry, reruns
# of the public repository's workflows, its variables (registry e0a26315). The push to the public
# test repository is the Leader's (6d73ccdb).
MAINTAINER_ONLY = re.compile(r"git push (?:origin|public)\b|gh release (?:create|edit)|gh run rerun|gh workflow run"
                             r"|gh variable set")
MAINTAINER_BLOCK = "# 维护者执行（见执行分工）"
LEADER_BLOCK = "# Leader 执行（见执行分工）"
# The registry entries the division of work transcribes (task cd7928c5).
REGISTRY = ("cd7928c5", "5166c8c0", "6d73ccdb", "eb02b921", "c94fc41d", "459d1d27", "e0a26315", "a5fec509",
            "b93b0fef", "f80b123c")
HEADING = re.compile(r"^(#{2,4}) (?:\d+ )?(.+?)\s*$", re.M)
STEP = re.compile(r"^### (\d+) (.+?)\s*$", re.M)


def _read(name: str) -> str:
    return (CHECKLIST / name).read_text(encoding="utf-8")


def _sections(name: str) -> dict[str, str]:
    """Each heading of a file (a step's number dropped) -> its text, up to the next heading no deeper."""
    text = _read(name)
    found = list(HEADING.finditer(text))
    sections = {}
    for index, match in enumerate(found):
        level = len(match.group(1))
        end = next((later.start() for later in found[index + 1:] if len(later.group(1)) <= level), len(text))
        sections[match.group(2)] = text[match.start():end]
    return sections


def _steps() -> list[tuple[int, str]]:
    return [(int(number), name) for number, name in STEP.findall(_read("SKILL.md"))]


def _step(name: str) -> str:
    assert name in {step for _, step in _steps()}, f"step {name} is missing"
    return _sections("SKILL.md")[name]


def _blocks(text: str) -> list[str]:
    return re.findall(r"```bash\n(.*?)```", text, re.S)


def _lines(text: str) -> list[str]:
    """Logical lines of the bash blocks in a text: comments dropped, backslash continuations joined."""
    lines = []
    for block in _blocks(text):
        for line in re.sub(r"\\\n\s*", " ", block).splitlines():
            line = line.split(" # ")[0].strip()
            if line and not line.startswith("#"):
                lines.append(line)
    return lines


def _chain(line: str) -> list[str]:
    return [part.strip() for part in line.split("&&") if part.strip()]


def _commands(text: str) -> list[str]:
    """The commands of a text's bash blocks, a chain split at each &&."""
    return [part for line in _lines(text) for part in _chain(line)]


def _everything() -> str:
    return "\n".join(_read(name) for name in FILES)


def _after(name: str) -> str:
    """The body from a step on."""
    text = _read("SKILL.md")
    return text[text.index(_step(name)):]


def _generate(tmp_path: Path, section: str | None = None, **state: str) -> str:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({**STATE, **state}), encoding="utf-8")
    run = subprocess.run([sys.executable, str(COMMANDS), str(path), *(["--section", section] if section else [])],
                         capture_output=True, text=True, encoding="utf-8", check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def _generated_lines(text: str) -> list[str]:
    return [line for line in re.sub(r"\\\n\s*", " ", text).splitlines() if line.strip() and not line.startswith("#")]


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _master_push_workflows() -> set[str]:
    names = set()
    for path in WORKFLOWS.glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = workflow.get("on", workflow.get(True)) or {}
        push = triggers.get("push") if isinstance(triggers, dict) else None
        if isinstance(push, dict) and "master" in push.get("branches", []):
            names.add(workflow["name"])
    return names


def _class_constant(path: Path, owner: str, name: str):
    """A literal assigned to ``name`` in class ``owner`` of a script, read without importing it."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ClassDef) and node.name == owner:
            for statement in node.body:
                if isinstance(statement, ast.Assign) and any(getattr(t, "id", None) == name for t in statement.targets):
                    return ast.literal_eval(statement.value)
    raise AssertionError(f"{owner}.{name} not found in {path}")


# ── the shape ──────────────────────────────────────────────────────────


def test_the_checklist_is_its_body_and_four_appendices():
    assert sorted(path.name for path in CHECKLIST.iterdir()) == sorted(FILES)
    body = _read("SKILL.md")
    assert re.match(r"---\nname: os-release\n", body)
    assert all(f"`{name}`" in body for name in APPENDICES)


def test_steps_are_numbered_in_order_and_every_heading_is_named_once():
    numbers = [number for number, _ in _steps()]
    assert numbers == list(range(1, len(numbers) + 1))
    names = [name for file in FILES[:-1] for name in _sections(file)]
    assert [name for name, count in Counter(names).items() if count > 1] == []
    assert [name for name, count in Counter(HEADING.findall(_read("rationale.md"))).items() if count > 1] == []


def test_every_step_has_a_command_a_pass_criterion_and_an_appendix():
    for _, name in _steps():
        text = _step(name)
        assert "```bash" in text or re.search(r"^`(?:python3|git) ", text, re.M) or "命令：" in text, name
        assert "通过：" in text, name
        assert re.search(r"(?:judgments|conditional|failures|rationale)\.md「", text), name


def test_every_pointer_in_the_checklist_names_a_heading_it_has():
    steps = {name for _, name in _steps()}
    for file in FILES:
        text = _read(file)
        for target, name in re.findall(r"(SKILL|judgments|conditional|failures|rationale)\.md「([^」]+)」", text):
            assert name in _sections(f"{target}.md"), (file, target, name)
        for name in re.findall(r"步骤「([^」]+)」", text):
            assert name in steps, (file, name)


def test_nothing_irreversible_comes_before_the_rehearsal_the_full_matrix_and_the_release_condition():
    order = [name for _, name in _steps()]
    wanted = ["预演", "挡发版清单", "完整矩阵", "放行条件", "提交与冻结", "打 tag", "推送"]
    assert [order.index(name) for name in wanted] == sorted(order.index(name) for name in wanted)
    body = _read("SKILL.md")
    assert body.index(_step("打 tag")) < body.index("以下不可逆") < body.index(_step("推送"))


# ── who runs what, as the registry says ────────────────────────────────


def test_who_runs_what_is_transcribed_from_the_registry_with_its_ids():
    """The table only retells the authorization registry, each line with the entry it cites, so a
    change of who may do what is made once, in the registry (ruling of 2026-12-08, item 12). Commit
    and tag are one approval since 12-19 (eb02b921); the pushes stay the maintainer's."""
    heading, section = next((h, s) for h, s in _sections("SKILL.md").items() if h.startswith("执行分工"))
    assert "发布流水线必须可中断" in heading
    assert [entry for entry in REGISTRY if entry not in section] == []
    assert "凡是会写 GitHub 的动作，一律由用户执行" not in section
    assert "批准之前不做发版提交、不打 tag" in section


def test_every_write_the_maintainer_keeps_is_marked_with_who_runs_it():
    """A bash block that holds a write the maintainer keeps opens with the maintainer's marker, the
    test repository's push with the Leader's; a prose line or table row naming such a write says
    whose it is. The push commands themselves are generated, and the block that generates them
    says the maintainer runs them."""
    for file in FILES:
        text = _read(file)
        for block in _blocks(text):
            if MAINTAINER_ONLY.search(block):
                assert block.startswith(MAINTAINER_BLOCK + "\n"), (file, block)
            if "<测试仓地址>" in block:
                assert block.startswith(LEADER_BLOCK), (file, block)
        prose = re.sub(r"```.*?```", "", text, flags=re.S)
        for line in prose.splitlines():
            if MAINTAINER_ONLY.search(line):
                assert "维护者" in line, (file, line)
    push = _blocks(_step("推送"))[0].splitlines()[0]
    assert "维护者执行" in push and "见执行分工" in push, push


# ── what goes public ───────────────────────────────────────────────────


def test_the_public_surface_is_defined_once_in_the_six_kinds_the_scan_reads():
    """Merge commits get no patch unless asked; a new file nobody has added is in neither git diff
    nor the history; the committer's name and e-mail ship with every push."""
    section = _sections("judgments.md")["公开面扫描"]
    kinds = re.findall(r"^(\d)\. (.+)$", section, re.M)
    assert [number for number, _ in kinds] == ["1", "2", "3", "4", "5", "6"]
    scanned = ast.literal_eval(re.search(r"^KINDS = (\{.*\})$", (ROOT / "scripts" / "release_scan.py").read_text(
        encoding="utf-8"), re.M).group(1))
    assert sorted(scanned) == [number for number, _ in kinds]
    for (_, line), word in zip(kinds, ("提交的说明", "合并提交", "路径", "未跟踪", "tag 说明", "邮箱"), strict=True):
        assert word in line, line
    assert _everything().count("就公开的内容有六类") == 1


def test_the_rehearsal_scans_both_drafts_and_the_worktree_with_a_word_list_kept_outside():
    command = " ".join(_lines(_step("预演")))
    for part in ("--words <词表>", "--message <提交说明草稿>", '--title "v<x.y.z> - <英文副标>"',
                 "--worktree <发版工作树>"):
        assert part in command, part
    assert set(re.findall(r"--words ([^\s`]+)", _everything())) == {"<词表>"}


def test_the_rescan_after_the_tag_reads_the_frozen_commit_and_the_tag_object():
    assert ('python3 scripts/release_scan.py --words <词表> --base v<上一版> --head "$SHA" --tag v<x.y.z>'
            in _commands(_step("打 tag")))
    assert "公开面" in _blocks(_step("完整矩阵"))[0].splitlines()[0]


# ── the gate before the tag ────────────────────────────────────────────


def test_the_rehearsal_table_is_the_scripts_stages_and_holds_the_full_run():
    """The full run (python3 -m pytest tests/ -n auto --dist loadfile) is a stage of the rehearsal, on
    the trial release commit, so the commit that is frozen later has been tested in release form."""
    stages = _class_constant(ROOT / "scripts" / "release_rehearsal.py", "Rehearsal", "STAGES")
    rows = re.findall(r"^\| (\d+) \| ([^|]+?) \| ([^|]+?) \|$", _step("预演"), re.M)
    assert [(int(number), title) for number, title, _ in rows] == [(i, t) for i, (_, t) in enumerate(stages, 1)]
    assert "`python3 -m pytest tests/ -n auto --dist loadfile`，在试发版提交上" in dict(
        (title, what) for _, title, what in rows)["全量测试"]


def test_every_release_runs_the_full_matrix_on_the_public_test_repository_before_approval():
    """Ruling of 2026-12-19 (item 3, registry 6d73ccdb): the candidate goes to a ci/** branch of the
    public test repository, whose push runs the full matrix (a public repository runs ci.yml's full
    job on every push), and the verdict is read for that commit before the maintainer is asked. The commit is
    the generator's, and only one the public-surface scan passed on: nothing is pushed otherwise."""
    (chain,) = [_chain(line) for line in _lines(_step("完整矩阵")) if TEST_PUSH in line]
    assert chain[:2] == ["SHA=$(python3 scripts/release_commands.py <状态文件> --scanned-sha)", TEST_PUSH]
    assert any(TEST_DELETE in command for command in chain[2:])
    query = next(command for command in chain if "release_ci.py" in command)
    ci = _workflow("ci.yml")
    for part in ("--branch ci/v<x.y.z>", '--sha "$SHA"', "--event push", f'--workflow "{ci["name"]}"'):
        assert part in query, query
    assert "ci/**" in ci.get("on", ci.get(True))["push"]["branches"]
    assert "!github.event.repository.private" in ci["jobs"]["full"]["if"]
    assert "完整矩阵全绿" in _step("放行条件")


@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize(("scanned", "push", "matrix", "status"), [
    (False, 0, 0, 1), (True, 1, 0, 1), (True, 0, 3, 3), (True, 0, 0, 0),
], ids=["unscanned", "push-fails", "matrix-red", "green"])
def test_the_matrix_block_deletes_only_the_branch_it_pushed_and_keeps_the_verdict(
        tmp_path: Path, shell: str, scanned: bool, push: int, matrix: int, status: int) -> None:
    """Re-check of the release process: with no scanned commit the block still deleted ci/v<x.y.z> on the test
    repository (perhaps an earlier run's branch) and ended 0. The block as written, in both shells, git and the
    CI query stood in for: no commit, nothing pushed or deleted; a failed push, nothing deleted; once pushed, the
    branch is deleted whatever the verdict, and the block ends with the verdict."""
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"no {shell}")
    state, calls, tools = tmp_path / "state.json", tmp_path / "calls.log", tmp_path / "tools"
    state.write_text(json.dumps({"version": "9.9.9", "sha": SHA, "passed": {"public_scan": SHA} if scanned else {}}),
                     encoding="utf-8")
    block = _blocks(_step("完整矩阵"))[0]
    for placeholder, value in (("<状态文件>", str(state)), ("<测试仓地址>", "test-repository"),
                               ("<测试仓 owner/name>", "example/test"), ("<x.y.z>", "9.9.9")):
        block = block.replace(placeholder, value)
    tools.mkdir()
    (tools / "git").write_text(f'#!/bin/sh\necho "git $*" >> "{calls}"\n'
                               f'case "$*" in *--delete*) exit 0;; esac\nexit {push}\n', encoding="utf-8")
    (tools / "python3").write_text(f'#!/bin/sh\ncase "$1" in *release_ci.py) echo "ci $*" >> "{calls}"; '
                                   f'exit {matrix};; esac\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    (tmp_path / "scripts").mkdir()
    shutil.copy2(COMMANDS, tmp_path / "scripts")

    run = subprocess.run([executable, *(["-f"] if shell == "zsh" else ["--noprofile", "--norc"]), "-c", block],
                         cwd=tmp_path, env={"PATH": str(tools), "HOME": str(tmp_path)}, capture_output=True,
                         text=True, check=False)

    made = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    assert run.returncode == status, (run.stderr, made)
    assert [line for line in made if line.startswith("git")] == [
        line for line, done in ((f'git -C .worktrees/release-9.9.9/clone push test-repository '
                                 f'{SHA}:refs/heads/ci/v9.9.9', scanned),
                                ("git -C .worktrees/release-9.9.9/clone push test-repository --delete ci/v9.9.9",
                                 scanned and not push)) if done]


def test_a_release_that_cannot_be_undone_is_judged_by_the_triage_standard_not_by_impression():
    section = _sections("conditional.md")["含无法撤销的改动"]
    for part in ("docs/finding-triage-standard.md", "未知按含", "换模型", "不凭印象"):
        assert part in section, part


def test_the_tag_waits_for_the_release_condition_defined_once():
    acting = "\n".join(_read(name) for name in FILES[:-1])  # rationale.md only explains it
    assert [name for name in HEADING.findall(acting) if name[1] == "放行条件"] == [("###", "放行条件")]
    assert re.findall(r"^(\d)\. ", _step("放行条件"), re.M) == ["1", "2", "3", "4"]
    assert "步骤「放行条件」" in _step("打 tag")


def test_nothing_after_the_freeze_names_head_but_the_freeze_and_the_frozen_check():
    commands = _commands(_after("提交与冻结")) + _commands(_read("failures.md"))
    assert {command for command in commands if "HEAD" in command} <= {FREEZE, FROZEN[0]}
    assert FREEZE in _commands(_step("提交与冻结"))


# ── the tag, the push and the remote check ─────────────────────────────


def test_the_tag_step_runs_the_generated_chain_that_makes_freezes_and_checks_the_tag(tmp_path):
    """Making the annotated tag, freezing its object and checking it are one && chain: a failed
    git tag -a (a lightweight tag of that name exists) stops it before a commit id can be frozen
    as the tag, and the frozen object must be a tag object that points at the frozen commit."""
    assert re.search(r"^`python3 scripts/release_commands.py <状态文件> --section tag`$", _step("打 tag"), re.M)
    chain = next(_chain(line) for line in _generated_lines(_generate(tmp_path, "tag")) if "git tag -a" in line)
    assert chain == [
        "git tag -a v<x.y.z> \"${SHA}\" -m 'v<x.y.z> - Subtitle'",
        'TAG=$(git rev-parse "refs/tags/v<x.y.z>")',
        'test "$(git cat-file -t "$TAG")" = tag',
        'test "$(git rev-parse "${TAG}^{commit}")" = "$SHA"',
        'echo "TAG=$TAG"',
    ]


def _git_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return env


def _repository(tmp_path: Path, env: dict[str, str]):
    repo = tmp_path / "wt"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (repo / "f").write_text("x", encoding="utf-8")
    git("add", "f")
    git("commit", "-q", "-m", "c")
    return repo, git


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash and git")
@pytest.mark.parametrize("lightweight", [False, True], ids=["fresh", "lightweight-tag-of-that-name"])
def test_the_generated_tag_chain_freezes_only_an_annotated_tag_on_the_frozen_commit(tmp_path, lightweight):
    env = _git_env(tmp_path)
    repo, git = _repository(tmp_path, env)
    sha = git("rev-parse", "HEAD")
    if lightweight:
        git("tag", "v1.2.3")
    script = _generate(tmp_path, "tag", version="1.2.3", sha=sha, title="v1.2.3 - Subtitle")
    run = subprocess.run(["bash", "--norc", "--noprofile", "-c", script], cwd=repo, env=env, capture_output=True,
                         text=True)
    if lightweight:
        assert run.returncode != 0 and "TAG=" not in run.stdout, run.stdout
        return
    assert run.returncode == 0, run.stderr
    made = re.search(r"^TAG=([0-9a-f]{40})$", run.stdout, re.M).group(1)
    assert git("cat-file", "-t", made) == "tag" and git("rev-parse", f"{made}^{{commit}}") == sha


def test_the_title_is_previewed_on_the_frozen_objects_after_the_tag_is_made():
    """The Release workflow takes its title from the tag message and a pushed v* tag cannot be
    moved, so the tag step runs the workflow's own title rule on the frozen commit and tag object."""
    text = _step("打 tag")
    chains = [_chain(line) for line in _lines(text) if "release_notes.py" in line]
    assert chains == [[*FROZEN, f"{SCRIPT} <x.y.z> --title-from-tag"]]
    assert text.index("--section tag") < text.index("--title-from-tag")


def test_every_release_notes_run_in_the_checklist_follows_the_frozen_check():
    runs = [_chain(line) for name in FILES for line in _lines(_read(name)) if "release_notes.py" in line]
    assert {tuple(chain[-1].split()[2:]) for chain in runs} == {("<x.y.z>", "--title-from-tag"), ("--check", "<x.y.z>")}
    assert all(chain[:-1] == FROZEN and chain[-1].startswith(SCRIPT) for chain in runs), runs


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
    """The checks of the tag step as the checklist writes them, run by bash on a real repository:
    a file in a new folder counts as a change, and a git status that fails (an unreadable index)
    stops the chain instead of reading as "no changes"."""
    checks = next(_chain(line) for line in _lines(_step("打 tag")) if "release_notes.py" in line)[:-1]
    env = _git_env(tmp_path)
    repo, git = _repository(tmp_path, env)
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


def test_the_release_push_is_generated_private_first_in_one_chain_and_the_checklist_pushes_nothing_else(tmp_path):
    """Only the generated file pushes the release, in one && chain: a failed push stops everything
    after it, the public master goes up only after the private tag, and the public tag last. The
    checklist's own pushes are the Leader's, to the public test repository."""
    assert "--section push --out" in _step("推送")
    assert [_chain(line) for line in _generated_lines(_generate(tmp_path, "push")) if "git push" in line] == [PUSHES]
    pushes = [found.strip() for name in FILES for command in _commands(_read(name))
              if "release_commands.py" not in command for found in re.findall(r"\bgit\b[^;{}]*\bpush\b[^;]*", command)]
    assert pushes == [TEST_PUSH, TEST_DELETE]


def test_no_variable_is_followed_by_a_colon_unbraced(tmp_path):
    """zsh reads "$SHA:r" as the :r modifier; "${SHA}:" is the same in both shells. Continuations joined first."""
    texts = [_read(name) for name in FILES] + [_generate(tmp_path)]
    assert [re.findall(r"\$\w+:", text.replace("\\\n", "")) for text in texts] == [[]] * len(texts)


@pytest.mark.parametrize("shell", [["bash", "--norc", "--noprofile", "-c"], ["zsh", "-f", "-c"]], ids=["bash", "zsh"])
def test_the_generated_push_refspecs_expand_to_the_frozen_objects_in_bash_and_zsh(tmp_path, shell):
    """The generated push section, git replaced by an echo: each refspec is the frozen object, then the ref."""
    if shutil.which(shell[0]) is None:
        pytest.skip(f"{shell[0]} is not installed")
    script = "git() { printf '%s\\n' \"$*\"; }\n" + _generate(tmp_path, "push")
    run = subprocess.run([*shell, script], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        f"push origin {SHA}:refs/heads/master", f"push origin {TAG}:refs/tags/v<x.y.z>",
        f"push public {SHA}:refs/heads/master", f"push public {TAG}:refs/tags/v<x.y.z>",
    ]


def test_both_remotes_are_checked_for_master_the_tag_and_its_commit(tmp_path):
    """The whole loop as generated: both remotes, each for the three refs, nothing that leaves it early."""
    assert re.search(r"^`python3 scripts/release_commands.py <状态文件> --verify`$", _step("核对远端"), re.M)
    loop = " ".join(line.strip() for line in _generate(tmp_path, "verify").splitlines() if line.strip())
    assert loop == ('for remote in origin public; do git ls-remote "$remote" refs/heads/master '
                    '"refs/tags/v<x.y.z>" "refs/tags/v<x.y.z>^{}" done')
    refs = shlex.split(re.search(r'git ls-remote "\$remote" (.*) done', loop).group(1))
    assert refs == ["refs/heads/master", "refs/tags/v<x.y.z>", "refs/tags/v<x.y.z>^{}"]


# ── after the release: read, and the maintainer writes ─────────────────


def test_the_release_entry_is_read_from_the_workflow_that_creates_it():
    """The run of the tag-triggered Release workflow for the frozen commit, then the entry itself
    from the frozen worktree. No command of the Leader's there writes."""
    commands = _commands(_step("Release 条目"))
    query = next(command for command in commands if "release_ci.py" in command)
    for part in (f"--workflow {_workflow('release.yml')['name']}", "--branch v<x.y.z>", "--sha <状态文件的 sha>",
                 "--event push"):
        assert part in query, query
    assert [_chain(line) for line in _lines(_step("Release 条目")) if "release_notes.py" in line] == [
        [*FROZEN, f"{SCRIPT} --check <x.y.z>"]]
    assert [command for command in commands if MAINTAINER_ONLY.search(command)] == []
    assert "不算通过" in _step("Release 条目")


def test_ci_is_read_for_the_frozen_commit_every_master_push_workflow_on_its_own():
    """Since 2026-12-03 (task b30989d3) the public push's CI verdict is read after the release, every
    master-push workflow filtered by commit, branch and event."""
    query = _step("公开仓 CI")
    command = re.search(r"`(python3 scripts/release_ci.py [^`]+)`", query).group(1)
    assert {name.strip('"') for name in re.findall(r'--workflow ("[^"]+"|\S+)', command)} == _master_push_workflows()
    for part in ("--repo <公开仓 owner/name>", "--sha <状态文件的 sha>", "--branch master", "--event push"):
        assert part in command, command


def test_a_desktop_only_failure_is_set_apart_only_when_the_release_ships_no_desktop():
    """Ruling of 2026-12-19 (item 6): a failure only in desktop steps, with no desktop package in the
    release, becomes a desktop task, shown by the logs; a failure in a shared step is red as before."""
    section = _sections("failures.md")["桌面专属失败"]
    for part in ("本版不带桌面包", "日志为证", "共用步骤失败的照旧"):
        assert part in section, part
    assert "failures.md「桌面专属失败」" in _sections("failures.md")["CI 结论"]


def test_failures_of_the_quarantined_jobs_are_recorded_only_in_their_known_shape():
    section = _sections("failures.md")["负载敏感作业"]
    # The mark's name is spelled only in the files it marks (tests/unit/test_ci_workflows.py).
    for part in ("LOAD_SENSITIVE", "timeout_after_send", "其余一律按 `fail` 处理", "连续 3 次"):
        assert part in section, part


# ── the appendices ─────────────────────────────────────────────────────


def test_the_conditional_modules_cover_every_module_the_facts_table_turns_on():
    source = (ROOT / "scripts" / "release_facts.py").read_text(encoding="utf-8")
    block = re.search(r'result\["modules"\] = \{(.*?)\n    \}', source, re.S).group(1)
    modules = re.findall(r'^\s*"(\w+)":', block, re.M)
    assert modules and [module for module in modules if f"`{module}`" not in _read("conditional.md")] == []


def test_the_judgments_are_six_with_four_levels_and_two_verdicts():
    sections = _sections("judgments.md")
    judged = {"CHANGELOG 取证", "升级须知是否写全", "各装法是否够得着", "扫描命中判读", "Codex 面的 kind", "失败归类"}
    assert judged <= set(sections)
    levels = sections["级别"]
    assert re.findall(r"^- (挡发版|须维护者定|未验|提示)：", levels, re.M) == ["挡发版", "须维护者定", "未验", "提示"]
    assert "「挡发版 N 项，不能进入打 tag 与推送」" in levels
    assert "「挡发版 0 项、未验 M 项，可以请维护者批准」" in levels
    assert "不能把「失败」或「未验」改成「通过」" in levels


def test_the_dependency_triage_keeps_its_four_rules_and_its_one_list():
    section = _sections("judgments.md")["依赖分流"]
    assert re.findall(r"^(\d)\. ", section, re.M) == ["1", "2", "3", "4"]
    assert "`BUILD_CHAIN`" in section and "`DEV_TOOLS`" in section and "--judge" in section


def test_the_bundled_prices_are_refreshed_while_preparing_without_a_timer():
    """Ruling of 2026-12-19 (item 5): a script regenerates the bundled tables while the release is
    prepared; entries still unverified after 30 days are a reminder, never a hold."""
    assert re.search(r"^`python3 scripts/refresh_bundled_pricing.py`$", _step("随包价目"), re.M)
    assert "不挡发版" in _step("随包价目")
    assert "不加任何定时器" in _sections("rationale.md")["随包价目"]


def test_online_checks_stay_out_of_the_offline_invariants():
    section = next(s for h, s in _sections("SKILL.md").items() if h.startswith("原则"))
    assert "check_invariants.sh" in section and "「未验」" in section


def test_every_checklist_file_is_in_the_scope_of_the_path_check():
    """I30 (and I30b, which shares its scope) read this repository's own skills: the appendices too."""
    spec = importlib.util.spec_from_file_location("check_data_paths_for_the_checklist", ROOT / "scripts" /
                                                  "check_data_paths.py")
    scanner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scanner)
    scope = set(scanner._files(ROOT))
    assert [name for name in FILES if CHECKLIST / name not in scope] == []
