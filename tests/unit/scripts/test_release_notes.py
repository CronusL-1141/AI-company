"""scripts/release_notes.py and the release workflow that drives it.

Every case copies the script into a scratch git repository (CHANGELOG, the five
I2 version sites, real annotated and lightweight tags) and runs it as a command,
the way a person or the workflow runs it. ``gh`` is a stand-in on PATH that
checks its arguments the way the real one does (subcommand, repo format, JSON
field names, a token) and serves releases from a state file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_notes.py"
SLUG = "owner/name"
VERSION = "1.18.0"
TAG = f"v{VERSION}"
TITLE = "v1.18.0 - Release Entries From the Tag"
# Where a failure on the runner points: the fix is made on the user's machine, never with a runner file.
RUNNER_FIX = "发版清单（os-release）「Release 条目」"

# Verbatim slices: leading newline, a non-version "## " heading inside, trailing
# blank lines, non-ASCII text. The notes file must carry exactly these bytes.
SECTION_NEW = (
    "\n### Added\n\n- Release entries come from the tag, Caf\u00e9 \u2705 \u53d1\u7248\n\n"
    "## Not a version heading\n\n- kept in the slice\n\n\n"
)
SECTION_OLD = "\n- Older entry.\n\n"
CHANGELOG = (
    "# Changelog\n\nIntro.\n\n"
    f"## [{VERSION}] - 2026-12-03\n{SECTION_NEW}"
    f"## [1.17.1] - 2026-11-18\n{SECTION_OLD}"
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the gh stand-in is an executable script with a shebang"
)

GH_STUB = r'''
import json, os, re, sys

VIEW_FIELDS = ["apiUrl", "assets", "author", "body", "createdAt", "databaseId", "id", "isDraft",
               "isImmutable", "isPrerelease", "name", "publishedAt", "tagName", "tarballUrl",
               "targetCommitish", "uploadUrl", "url", "zipballUrl"]
LIST_FIELDS = ["createdAt", "isDraft", "isImmutable", "isLatest", "isPrerelease", "name",
               "publishedAt", "tagName"]


def die(message, code=1):
    sys.stderr.write(message + "\n")
    sys.exit(code)


args = sys.argv[1:]
with open(os.environ["GH_STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if not os.environ.get("GH_TOKEN"):
    die("To get started with GitHub CLI, please run:  gh auth login", 4)
if args[:1] != ["release"] or args[1:2] not in (["view"], ["list"]):
    die(f"unknown command {' '.join(args[:2])!r} for the gh stand-in")

positional, options, rest = [], {}, args[2:]
while rest:
    item = rest.pop(0)
    if item.startswith("--"):
        if not rest:
            die(f"flag needs an argument: {item}")
        options[item] = rest.pop(0)
    else:
        positional.append(item)
unknown_flags = set(options) - {"--repo", "--json", "--limit"}
if unknown_flags:
    die(f"unknown flag: {sorted(unknown_flags)[0]}")
repo = options.get("--repo", "")
if not re.fullmatch(r"(?:[^/\s]+/)?[^/\s]+/[^/\s]+", repo):
    die(f'expected the "[HOST/]OWNER/REPO" format, got "{repo}"')
known = VIEW_FIELDS if args[1] == "view" else LIST_FIELDS
fields = options.get("--json", "").split(",")
for field in fields:
    if field not in known:
        die(f'Unknown JSON field: "{field}"\nAvailable fields:\n  ' + "\n  ".join(known))
if os.environ.get("GH_STUB_OFFLINE"):
    die("error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com")

with open(os.environ["GH_STUB_STATE"], encoding="utf-8") as fh:
    releases = json.load(fh).get(repo, {})


def record(tag, release):
    full = {"tagName": tag, "name": "", "body": "", "isDraft": False, "isPrerelease": False,
            "isLatest": False, "publishedAt": "2026-12-03T00:00:00Z", **release}
    return {field: full.get(field) for field in sorted(fields)}


if args[1] == "list":
    if positional:
        die(f"accepts 0 arg(s), received {len(positional)}")
    print(json.dumps([record(tag, rel) for tag, rel in releases.items()], separators=(",", ":")))
    sys.exit(0)
if len(positional) != 1:
    die(f"accepts at most 1 arg(s), received {len(positional)}")
release = releases.get(positional[0])
if release is None:
    die("release not found")
print(json.dumps(record(positional[0], release), separators=(",", ":"), ensure_ascii=False))
'''


def _git_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GH_"))}
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    return env


class Repo:
    """A scratch checkout holding the script, plus a gh stand-in on PATH."""

    def __init__(self, base: Path) -> None:
        self.path = base / "repo"
        self.bin = base / "bin"
        self.state = base / "gh-state.json"
        self.log = base / "gh-calls.jsonl"
        self.env = _git_env(base / "home")
        self.bin.mkdir()
        stub = self.bin / "gh"
        stub.write_text(f"#!{sys.executable}\n{GH_STUB}", encoding="utf-8")
        stub.chmod(0o755)
        self.env.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}", GH_TOKEN="stub-token",
            GH_STUB_STATE=str(self.state), GH_STUB_LOG=str(self.log),
        )
        self.releases({})
        self.path.mkdir()
        self.write_tree()
        self.git("init", "-q", "-b", "master")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "release")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd or self.path, env=self.env,
                              capture_output=True, text=True, check=True)
        return proc.stdout

    def write_tree(self) -> None:
        files = {
            "CHANGELOG.md": CHANGELOG,
            "pyproject.toml": f'[project]\nname = "x"\nversion = "{VERSION}"\n',
            "src/aiteam/__init__.py": f'__version__ = "{VERSION}"\n',
            "plugin/.claude-plugin/plugin.json": json.dumps({"version": VERSION}),
            "plugin/.claude-plugin/marketplace.json": json.dumps({"plugins": [{"version": VERSION}]}),
            ".claude-plugin/marketplace.json": json.dumps({"plugins": [{"version": VERSION}]}),
        }
        for relative, text in files.items():
            (self.path / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.path / relative).write_text(text, encoding="utf-8", newline="\n")
        (self.path / "scripts").mkdir(exist_ok=True)
        shutil.copy2(SCRIPT, self.path / "scripts" / "release_notes.py")

    def tag(self, *message: str) -> None:
        """Annotated tag with the given -m paragraphs; none makes a lightweight tag."""
        flags = [part for paragraph in message for part in ("-m", paragraph)]
        self.git("tag", *(["-a", *flags] if message else []), TAG)

    def releases(self, releases: dict[str, dict]) -> None:
        self.state.write_text(json.dumps({SLUG: releases}), encoding="utf-8")

    def gh_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def run(self, *args: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        where = cwd or self.path
        return subprocess.run(
            [sys.executable, str(where / "scripts" / "release_notes.py"), *args],
            cwd=where, env={**self.env, **env}, capture_output=True, text=True, encoding="utf-8",
        )


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _printed_command(stdout: str, verb: str = "create") -> str:
    """The printed gh release <verb> command, continuation lines joined."""
    start = stdout.index(f"gh release {verb} ")
    return re.sub(r"\s*\\\n\s*", " ", stdout[start:].split("\n\n", 1)[0])


# ── the person-run mode keeps its behavior ─────────────────────────────


def test_person_mode_writes_the_verbatim_slice_and_prints_the_command(repo: Repo) -> None:
    repo.tag(TITLE)
    out = repo.path / "notes.md"
    proc = repo.run(VERSION, "--repo", SLUG, "--out", str(out))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out.read_bytes() == SECTION_NEW.encode("utf-8")
    command = _printed_command(proc.stdout)
    assert f"gh release create {TAG} --repo {SLUG} --verify-tag --title {TAG} --notes-file" in command
    assert repo.gh_calls() == []


def test_person_mode_also_prints_the_edit_for_an_entry_that_is_already_there(repo: Repo) -> None:
    """Offline the script cannot tell whether the entry exists, so it prints both writes:
    create for a missing entry, edit (title and body from this checkout) for a wrong one."""
    repo.tag(TITLE)
    out = repo.path / "notes.md"
    proc = repo.run(VERSION, "--repo", SLUG, "--title-from-tag", "--out", str(out))
    assert proc.returncode == 0, proc.stdout
    edit = _printed_command(proc.stdout, "edit")
    assert edit.startswith(f"gh release edit {TAG} --repo {SLUG} --title '{TITLE}' --notes-file ")
    assert edit.endswith(str(out))


def test_person_mode_passes_an_explicit_title_through(repo: Repo) -> None:
    repo.tag(TITLE)
    proc = repo.run(VERSION, "--repo", SLUG, "--title", "v1.18.0 - Hand Written")
    assert proc.returncode == 0, proc.stdout
    assert "--title 'v1.18.0 - Hand Written'" in _printed_command(proc.stdout)


def test_backfill_is_required_for_a_version_other_than_the_tree(repo: Repo) -> None:
    plain = repo.run("1.17.1", "--repo", SLUG)
    backfill = repo.run("1.17.1", "--repo", SLUG, "--backfill")
    assert plain.returncode == 1 and "--backfill" in plain.stdout
    assert backfill.returncode == 0, backfill.stdout
    assert "gh release create v1.17.1" in backfill.stdout


def test_check_compares_with_the_online_body_and_degrades_offline(repo: Repo) -> None:
    repo.tag(TITLE)
    repo.releases({TAG: {"body": SECTION_NEW, "name": TITLE, "isLatest": True}})
    same = repo.run("--check", VERSION, "--repo", SLUG)
    offline = repo.run("--check", VERSION, "--repo", SLUG, GH_STUB_OFFLINE="1")
    assert same.returncode == 0 and "逐字节一致" in same.stdout and f"latest 徽章 = {TAG}" in same.stdout
    assert offline.returncode == 0 and "--check 跳过" in offline.stdout


@pytest.mark.parametrize(
    "release",
    [
        pytest.param({"body": SECTION_NEW.strip(), "name": TITLE, "isLatest": True}, id="different-body"),
        pytest.param({"body": SECTION_NEW, "name": TITLE, "isLatest": False}, id="not-latest"),
    ],
)
def test_check_on_the_runner_reports_the_difference_and_points_to_the_checklist(repo: Repo, release) -> None:
    """The workflow's last step: the entry changed between prepare and check, or the badge
    is elsewhere. The log shows what differs; the fix is release step "Release 条目", not a command naming a
    file of this runner."""
    repo.tag(TITLE)
    repo.releases({TAG: release, **({} if release["isLatest"] else {"v1.17.1": {"isLatest": True}})})
    proc = repo.run("--check", TAG, "--repo", SLUG, "--in-workflow")
    assert proc.returncode == 1, proc.stdout
    assert RUNNER_FIX in proc.stdout
    assert "--notes-file" not in proc.stdout and "gh release edit" not in proc.stdout


def test_in_workflow_is_only_for_check(repo: Repo) -> None:
    proc = repo.run(VERSION, "--repo", SLUG, "--in-workflow")
    assert proc.returncode == 2 and "--in-workflow" in proc.stderr


def test_check_on_a_wrong_latest_badge_names_the_flag_and_not_a_new_entry(repo: Repo) -> None:
    repo.tag(TITLE)
    repo.releases({TAG: {"body": SECTION_NEW, "name": TITLE},
                   "v1.17.1": {"body": SECTION_OLD, "name": "v1.17.1 - Older", "isLatest": True}})
    proc = repo.run("--check", VERSION, "--repo", SLUG)
    assert proc.returncode == 1, proc.stdout
    assert f"gh release edit {TAG} --repo {SLUG} --latest" in proc.stdout
    assert "gh release create" not in proc.stdout


# ── the title comes from the annotated tag ─────────────────────────────


def _workflow_run(repo: Repo, *extra: str, cwd: Path | None = None, **env: str):
    """Run the workflow mode; return the process and the key=value pairs it wrote."""
    output = (cwd or repo.path).parent / "github-output"
    output.write_text("", encoding="utf-8")  # the runner hands each step an empty file
    proc = repo.run(TAG, "--repo", SLUG, "--workflow-output", str(output), *extra, cwd=cwd, **env)
    pairs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    return proc, pairs


def test_title_is_the_first_line_of_the_annotated_tag(repo: Repo) -> None:
    repo.tag(TITLE, "Longer notes about the release stay out of the title.")
    proc = repo.run(VERSION, "--repo", SLUG, "--title-from-tag")
    assert proc.returncode == 0, proc.stdout
    assert f"--title '{TITLE}'" in _printed_command(proc.stdout)


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        pytest.param(None, "lightweight", id="lightweight-tag"),
        pytest.param(("",), "说明是空的", id="empty-message"),
        pytest.param(("v1.18.0 \u2014 Release Entries",), "em dash", id="em-dash-in-title"),
        pytest.param((TITLE, "Body \u2014 aside."), "em dash", id="em-dash-in-body"),
        pytest.param(("release: v1.18.0 - Release Entries",), f"{TAG} - <", id="title-without-tag-name"),
    ],
)
def test_a_tag_without_a_usable_title_fails_in_both_modes(repo: Repo, message, reason) -> None:
    repo.tag(*(message or ()))
    person = repo.run(VERSION, "--repo", SLUG, "--title-from-tag")
    workflow, pairs = _workflow_run(repo)
    for proc in (person, workflow):
        assert proc.returncode == 1, proc.stdout
        assert reason in proc.stdout
        assert "gh release create" not in proc.stdout
    assert pairs == {}
    assert repo.gh_calls() == []


def test_a_missing_tag_fails_the_workflow_mode(repo: Repo) -> None:
    proc, pairs = _workflow_run(repo)
    assert proc.returncode == 1 and f"本地没有 tag {TAG}" in proc.stdout
    assert pairs == {}


# ── the workflow mode: prepare, then create or confirm ─────────────────


def test_workflow_mode_hands_over_create_with_the_same_bytes(repo: Repo) -> None:
    repo.tag(TITLE)
    person_notes = repo.path / "person.md"
    assert repo.run(VERSION, "--repo", SLUG, "--out", str(person_notes)).returncode == 0
    proc, pairs = _workflow_run(repo)
    assert proc.returncode == 0, proc.stdout
    assert pairs.keys() == {"action", "title", "notes_file"}
    assert (pairs["action"], pairs["title"]) == ("create", TITLE)
    notes = Path(pairs["notes_file"]).read_bytes()
    assert notes == SECTION_NEW.encode("utf-8") == person_notes.read_bytes()
    assert "gh release create" not in proc.stdout
    assert [call[:2] for call in repo.gh_calls()] == [["release", "view"]]


def test_workflow_mode_confirms_an_entry_with_the_same_body(repo: Repo) -> None:
    repo.tag(TITLE)
    repo.releases({TAG: {"body": SECTION_NEW, "name": TITLE}})
    proc, pairs = _workflow_run(repo)
    assert proc.returncode == 0, proc.stdout
    assert (pairs["action"], pairs["title"]) == ("exists", TITLE)
    assert "逐字节一致" in proc.stdout


@pytest.mark.parametrize(
    ("release", "env", "reason"),
    [
        pytest.param({"body": SECTION_NEW.strip()}, {}, "正文与线上不一致", id="different-body"),
        pytest.param({"body": SECTION_NEW, "isDraft": True}, {}, "草稿", id="draft"),
        pytest.param(None, {"GH_STUB_OFFLINE": "1"}, "不降级", id="offline"),
    ],
)
def test_workflow_mode_fails_when_it_cannot_confirm(repo: Repo, release, env, reason) -> None:
    repo.tag(TITLE)
    repo.releases({TAG: release} if release else {})
    proc, pairs = _workflow_run(repo, **env)
    assert proc.returncode == 1, proc.stdout
    assert reason in proc.stdout
    assert pairs == {}
    # The fix is made on the user's machine, never with a file of this runner.
    assert RUNNER_FIX in proc.stdout and f"release_notes.py {VERSION} --title-from-tag" in proc.stdout
    assert "--notes-file" not in proc.stdout


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(("--title", TITLE), id="title"),
        pytest.param(("--backfill",), id="backfill"),
        pytest.param(("--check", TAG), id="check"),
    ],
)
def test_workflow_mode_refuses_the_person_options(repo: Repo, extra) -> None:
    repo.tag(TITLE)
    proc, pairs = _workflow_run(repo, *extra)
    assert proc.returncode == 2 and "--workflow-output 是 workflow 专用模式" in proc.stderr
    assert pairs == {}


# ── the workflow file ──────────────────────────────────────────────────

WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _workflow_file() -> tuple[str, dict]:
    import yaml

    text = WORKFLOW.read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def _steps() -> list[dict]:
    return _workflow_file()[1]["jobs"]["release"]["steps"]


def test_workflow_runs_on_v_tags_only_with_write_access_to_contents() -> None:
    text, workflow = _workflow_file()
    assert workflow.get("on", workflow.get(True)) == {"push": {"tags": ["v*"]}}
    assert workflow["permissions"] == {"contents": "write"}
    assert workflow["jobs"]["release"]["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "\u2014" not in text


def _job_runs_in(repository: dict[str, bool]) -> bool:
    """The job's ``if`` read for a repository with these flags. Only negation, and, or,
    parentheses and github.event.repository.<flag> are understood; anything else in
    the condition fails the test instead of being guessed."""
    condition = _workflow_file()[1]["jobs"]["release"]["if"]
    inner = re.fullmatch(r"\$\{\{(.*)\}\}", condition.strip(), re.S)
    assert inner, condition
    tokens = re.findall(r"github\.event\.repository\.\w+|&&|\|\||!|\(|\)|\S+", inner.group(1))
    words = {"&&": "and", "||": "or", "!": "not", "(": "(", ")": ")"}
    python = []
    for token in tokens:
        if token in words:
            python.append(words[token])
        else:
            flag = token.removeprefix("github.event.repository.")
            assert flag != token and flag in repository, f"unreadable token {token!r} in {condition!r}"
            python.append(str(repository[flag]))
    return eval(" ".join(python), {"__builtins__": {}})  # noqa: S307 - built from the checked tokens above


@pytest.mark.parametrize(
    ("repository", "runs"),
    [
        pytest.param({"private": False, "fork": False}, True, id="public"),
        pytest.param({"private": True, "fork": False}, False, id="private"),
        pytest.param({"private": False, "fork": True}, False, id="public-fork"),
    ],
)
def test_the_release_job_runs_in_the_public_repository_and_not_in_a_fork(repository, runs) -> None:
    """A public fork with Actions on would otherwise publish a Release of its own for every
    v* tag pushed to it; the private repository never has Release entries."""
    assert _job_runs_in(repository) is runs


def test_workflow_reads_exactly_the_outputs_the_script_writes(repo: Repo) -> None:
    repo.tag(TITLE)
    _, pairs = _workflow_run(repo)
    text, _ = _workflow_file()
    assert set(re.findall(r"steps\.prepare\.outputs\.(\w+)", text)) == set(pairs)
    create = next(step for step in _steps() if "gh release create" in step.get("run", ""))
    assert create["if"] == "steps.prepare.outputs.action == 'create'"
    assert "--verify-tag" in create["run"]


def test_the_last_check_runs_as_on_the_runner() -> None:
    """Its failure output must not hand out a fix that names a file of the runner."""
    assert _steps()[-1]["run"] == 'python scripts/release_notes.py --check "$TAG" --repo "$REPO" --in-workflow'


def test_the_fetch_step_turns_the_checkout_tag_back_into_the_annotated_one(repo: Repo, tmp_path: Path) -> None:
    """actions/checkout v4 fetches a tag push as ``+<commit>:refs/tags/<tag>`` at depth 1
    (src/ref-helper.ts getRefSpec), which leaves a lightweight ref with no message. The
    workflow's own fetch step must bring the tag object back."""
    repo.tag(TITLE)
    clone = tmp_path / "checkout"
    sha = repo.git("rev-parse", "HEAD").strip()
    repo.git("init", "-q", str(clone), cwd=tmp_path)
    repo.git("remote", "add", "origin", repo.path.as_uri(), cwd=clone)
    repo.git("fetch", "--no-tags", "--prune", "--no-recurse-submodules", "--depth=1", "origin",
             f"+{sha}:refs/tags/{TAG}", cwd=clone)
    repo.git("checkout", "-q", "--force", f"refs/tags/{TAG}", cwd=clone)
    assert repo.git("cat-file", "-t", f"refs/tags/{TAG}", cwd=clone).strip() == "commit"

    before, _ = _workflow_run(repo, cwd=clone)
    assert before.returncode == 1 and "lightweight" in before.stdout

    fetch = next(step["run"] for step in _steps() if "git fetch" in step.get("run", ""))
    subprocess.run(["bash", "-c", fetch], cwd=clone, env={**repo.env, "TAG": TAG}, check=True,
                   capture_output=True)
    assert repo.git("cat-file", "-t", f"refs/tags/{TAG}", cwd=clone).strip() == "tag"
    assert repo.git("rev-parse", "--is-shallow-repository", cwd=clone).strip() == "true"

    after, pairs = _workflow_run(repo, cwd=clone)
    assert after.returncode == 0, after.stdout
    assert (pairs["action"], pairs["title"]) == ("create", TITLE)
