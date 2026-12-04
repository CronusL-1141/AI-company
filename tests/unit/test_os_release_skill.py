"""The release checklist names the objects frozen at steps 7 and 8 in every step after them.

Between the commit and the public push a full run on a test machine is made, a tag
is cut and the user pushes, often from other shells and while other commits land; a
command that says HEAD, a branch name or a local tag name there can push, check or
tag a different object. The full CI matrix runs on the public push, and the
after-release check reads its verdict for the frozen commit.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "plugin" / "skills" / "os-release" / "SKILL.md"
WORKFLOWS = ROOT / ".github" / "workflows"
BRANCH = '"$SHA:refs/heads/master"'
TAG = '"$TAG:refs/tags/v<x.y.z>"'


def _lines(*steps: str) -> list[str]:
    """Logical lines of the bash blocks under the given step headings: comments
    dropped, backslash continuations joined."""
    text = SKILL.read_text(encoding="utf-8")
    lines = []
    for step in steps:
        section = re.search(rf"^## {re.escape(step)}\. .*?(?=^## )", text, re.M | re.S)
        assert section, f"step {step} is missing"
        for block in re.findall(r"```bash\n(.*?)```", section.group(0), re.S):
            lines += [line.split(" # ")[0].strip() for line in re.sub(r"\\\n\s*", " ", block).splitlines()
                      if line.strip()]
    return lines


def _commands(*steps: str) -> list[str]:
    """The commands of those lines, a chain split at each &&."""
    return [part.strip() for line in _lines(*steps) for part in line.split("&&") if part.strip()]


def _master_push_workflows() -> set[str]:
    names = set()
    for path in WORKFLOWS.glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = workflow.get("on", workflow.get(True)) or {}
        push = triggers.get("push") if isinstance(triggers, dict) else None
        if isinstance(push, dict) and "master" in push.get("branches", []):
            names.add(workflow["name"])
    return names


def test_branch_pushes_and_the_tag_name_the_frozen_commit():
    commands = _commands("7b", "8", "9")
    branch_pushes = [command for command in commands if command.startswith("git push") and "heads" in command]
    tags = [command for command in commands if command.startswith("git tag")]
    assert sorted(command.split()[2] for command in branch_pushes) == ["origin", "public"]
    assert all(BRANCH in command for command in branch_pushes)
    assert tags and all('"$SHA"' in command.split() for command in tags)
    assert [command for command in commands if "HEAD" in command] == []


def test_tag_is_made_frozen_and_checked_in_one_chain():
    """Making the annotated tag, freezing its object and checking it are one &&
    chain: a failed git tag -a (a lightweight tag of that name exists) stops it
    before a commit SHA can be frozen as the tag, and the frozen object must be
    a tag object that points at the frozen commit."""
    chain = next(line for line in _lines("8") if "git tag -a" in line)
    steps = [step.strip() for step in chain.split("&&")]
    assert steps == [
        'git tag -a v<x.y.z> "$SHA" -m "<与 commit 标题同义的一行>"',
        'TAG=$(git rev-parse "refs/tags/v<x.y.z>")',
        'test "$(git cat-file -t "$TAG")" = tag',
        'test "$(git rev-parse "$TAG^{commit}")" = "$SHA"',
        'echo "TAG=$TAG"',
    ]


def test_tag_pushes_name_the_frozen_tag_object():
    """Both remotes get the frozen tag object, never the local name."""
    pushes = [command for command in _commands("7b", "8", "9") if command.startswith("git push")]
    tag_pushes = [command for command in pushes if "tags" in command]
    assert sorted(command.split()[2] for command in tag_pushes) == ["origin", "public"]
    assert all(TAG in command for command in tag_pushes)
    assert all(BRANCH in command or TAG in command for command in pushes), pushes


def test_public_tag_waits_for_the_public_branch():
    """A failed public branch push stops the chain before the public tag."""
    chain = next(line for line in _lines("9") if f"git push public {BRANCH}" in line)
    assert chain.index(f"git push public {BRANCH}") < chain.index(f"&& git push public {TAG}")


def test_ci_is_read_for_the_frozen_sha_one_workflow_at_a_time():
    """Since 2026-12-03 (task b30989d3) the release gate is the public push: step 11
    reads that run's verdict, every master-push workflow on its own."""
    assert any('REPO=$(git remote get-url public)' in line for line in _lines("11")), _lines("11")
    queries = [command for command in _commands("11") if command.startswith("gh run list")]
    workflows = [re.search(r'-w ("[^"]+"|\S+)', query) for query in queries]
    assert queries and all(workflows), queries
    queried = {workflow.group(1).strip('"') for workflow in workflows}
    assert queried == _master_push_workflows()
    for query in queries:
        assert all(flag in query for flag in ('-b master', '-c "$SHA"', '-e push')), query


def test_both_remotes_are_checked_against_the_frozen_sha():
    checks = [command for command in _commands("9") if "git ls-remote" in command]
    assert any("origin public" in command for command in _commands("9"))
    assert checks and all("refs/heads/master" in check and "refs/tags/v<x.y.z>^{}" in check for check in checks)
