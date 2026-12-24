"""The rehearsal's own parts: the generated release commands (release_commands.py), the real-folder
guard (release_rehearsal.Guard), how a stage reaches its verdict (only this run's outputs, the
worktree snapshot, git run like every other command, the dependency triage with human judgments),
the database copy of the upgrade drill (release_drill.py) and the preview checks of the isolated
Codex install (check_codex_isolated_install.py). Each stage end to end is covered by the
fault-injection acceptance of the release process design, not here."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import GIT, git, script_module, use_home

commands = script_module("release_commands")
drill = script_module("release_drill")
codex = script_module("check_codex_isolated_install")


def _account(tmp_path: Path, monkeypatch, config: str = "") -> None:
    """The account the rehearsal runs as: its home's git configuration names its user, as a release
    machine's does (a test's own home names none, and a GitHub runner makes none up), plus ``config``."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".gitconfig").write_text("[user]\n\tname = Release Person\n\temail = release@example.invalid\n" + config,
                                     encoding="utf-8")
    use_home(monkeypatch, home)


def _repo(path: Path) -> str:
    path.mkdir()
    git(path, "init", "-q", "-b", "master")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    git(path, "add", "-A")
    subprocess.run([*GIT, "-C", str(path), "commit", "-q", "-m", "a"], check=True)
    return git(path, "rev-parse", "HEAD").strip()


# ---------------------------------------------------------------- release_commands.py


def test_a_variable_before_a_colon_is_always_braced() -> None:
    """zsh reads $SHA:r as a modifier and eats the r of refs (v1.18.0, the first push failed)."""
    state = {"version": "9.9.9", "sha": "a" * 40, "tag_object": "b" * 40, "title": "v9.9.9 - Test"}
    for section in commands.SECTIONS:
        text = commands.render(state, section)
        assert not [line for line in text.splitlines() if "$SHA:" in line or "$TAG:" in line], text


def test_the_public_tag_goes_out_last_and_every_push_waits_for_the_one_before() -> None:
    text = commands.render({"version": "9.9.9", "sha": "a" * 40, "tag_object": "b" * 40}, "push")
    pushes = [line for line in text.splitlines() if "git push" in line]
    assert [p.split()[p.split().index("push") + 1] for p in pushes] == ["origin", "origin", "public", "public"]
    assert "refs/tags/v9.9.9" in pushes[-1] and all(line.lstrip().startswith("&&") for line in pushes[1:])


def test_a_section_without_its_values_is_not_written() -> None:
    with pytest.raises(KeyError, match="tag_object"):
        commands.render({"version": "9.9.9", "sha": "a" * 40}, "push")
    assert "push: not yet" in commands.render_all({"version": "9.9.9", "sha": "a" * 40, "title": "t"})


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_the_generated_commands_tag_push_and_verify(tmp_path: Path, shell: str) -> None:
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell}")
    sha = _repo(tmp_path / "repo")
    repo = tmp_path / "repo"
    for remote in commands.REMOTES:
        git(tmp_path, "init", "-q", "--bare", str(tmp_path / f"{remote}.git"))
        git(repo, "remote", "add", remote, str(tmp_path / f"{remote}.git"))
    state = {"version": "9.9.9", "sha": sha, "title": "v9.9.9 - Test"}
    env_git = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    run = [shell, "-c"] if shell == "bash" else [shell, "-f", "-c"]
    tagged = subprocess.run([*run, commands.render(state, "tag")], cwd=repo, capture_output=True, text=True,
                            env={**os.environ, **env_git}, check=False)
    assert tagged.returncode == 0, tagged.stderr
    state["tag_object"] = tagged.stdout.strip().removeprefix("TAG=")
    assert git(repo, "cat-file", "-t", state["tag_object"]).strip() == "tag"
    pushed = subprocess.run([*run, commands.render(state, "push")], cwd=repo, capture_output=True, text=True,
                            check=False)
    assert pushed.returncode == 0, pushed.stderr
    assert commands.verify(state, repo) == []
    state["sha"] = "c" * 40
    assert len(commands.verify(state, repo)) == 4  # master and the peeled tag, on both remotes


@pytest.mark.parametrize(("passed", "prints"), [
    ({"public_scan": "a" * 40}, True), ({}, False), ({"public_scan": "c" * 40}, False),
], ids=["scanned", "never-scanned", "scanned-another"])
def test_the_matrix_gets_only_a_commit_the_scan_passed_on(tmp_path: Path, passed: dict, prints: bool) -> None:
    """What the full matrix pushes to the public test repository: stdout is the commit a shell assigns, or
    nothing at all, the why on stderr."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"version": "9.9.9", "sha": "a" * 40, "passed": passed}), encoding="utf-8")
    run = subprocess.run([sys.executable, commands.__file__, str(state), "--scanned-sha"], capture_output=True,
                         text=True, encoding="utf-8", check=False)
    assert (run.returncode, run.stdout) == ((0, "a" * 40 + "\n") if prints else (1, ""))
    assert ("没按当前词表扫过" in run.stderr) != prints


# ---------------------------------------------------------------- the guard


def test_the_guard_names_a_new_file_in_the_data_folder_and_a_refused_write(tmp_path: Path) -> None:
    rehearsal = script_module("release_rehearsal")
    _repo(tmp_path / "repo")
    data, work = tmp_path / "data", tmp_path / "work"
    data.mkdir()
    (data / "aiteam.db-wal").write_text("", encoding="utf-8")
    guard = rehearsal.Guard(tmp_path / "repo", data, work)
    guard.check("quiet", f"cp: {work}/x: Operation not permitted")  # below the work folder: not a real place
    (data / "aiteam.db-shm").write_text("", encoding="utf-8")  # what a running service makes and removes
    guard.check("volatile", "")
    (data / "probe.txt").write_text("x", encoding="utf-8")
    with pytest.raises(rehearsal.GuardTripped, match="probe.txt") as tripped:
        guard.check("writer", "", sandboxed=True)
    assert "别的进程" in str(tripped.value)
    (data / "probe.txt").unlink()
    with pytest.raises(rehearsal.GuardTripped, match="被内核沙箱拒绝"):
        guard.check("refused", f"PermissionError: [Errno 1] Operation not permitted: '{data}/probe.txt'")


def _rehearsal(tmp_path: Path, *extra: str, started: bool = True):
    """A rehearsal of the repository ``repo`` (made on first use) in the work folder ``work``; ``started``: its run
    folder made, as ``execute`` makes it."""
    rehearsal = script_module("release_rehearsal")
    if not (tmp_path / "repo").is_dir():
        _repo(tmp_path / "repo")
    args = rehearsal.arguments().parse_args(["--version", "9.9.9", "--previous", "v9.9.8", "--worktree",
                                              str(tmp_path / "repo"), "--workdir", str(tmp_path / "work"),
                                              "--no-sandbox", "--data-dir", str(tmp_path / "data"), *extra])
    run = rehearsal.Rehearsal(args)
    if started:
        run.logs.mkdir(parents=True)
    return rehearsal, run


def test_a_command_s_data_is_not_mixed_with_what_it_warns_about(tmp_path: Path) -> None:
    rehearsal, run = _rehearsal(tmp_path)
    warns_then_answers = "import sys; sys.stderr.write('npm warn Unknown env config\\n'); print('{\"v\": 2}')"
    result = run.run("audit", [sys.executable, "-c", warns_then_answers])
    assert json.loads(result.stdout) == {"v": 2}
    assert rehearsal.tail(rehearsal.said(result)) == ['{"v": 2}', "npm warn Unknown env config"]
    assert "npm warn Unknown env config" in (run.logs / "audit.log").read_text(encoding="utf-8")


def test_a_command_inherits_only_tools_locale_and_network_settings(tmp_path: Path, monkeypatch) -> None:
    """What the launching shell or a test runner sets (a pytest temp root, a session's folders) stays out:
    the commands write only below the work folder, the way a CI runner starts them."""
    _, run = _rehearsal(tmp_path)
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("SOME_TOOL_RUNTIME_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    env = run.env()
    assert {"PYTEST_DEBUG_TEMPROOT", "SOME_TOOL_RUNTIME_DIR"}.isdisjoint(env)
    assert env["PATH"] == os.environ["PATH"] and env["HTTPS_PROXY"] == "http://127.0.0.1:1"
    assert "PYTHONDONTWRITEBYTECODE" not in env  # Python writes bytecode as on a runner (a test counts it)
    folders = [value for value in env.values() if value.startswith(str(tmp_path))]
    assert folders and all(Path(value).is_relative_to(run.work) for value in folders)


def test_a_stage_left_out_is_listed_as_skipped(tmp_path: Path, monkeypatch) -> None:
    """A partial rehearsal says so in its result: every stage not run has its row."""
    rehearsal, run = _rehearsal(tmp_path, "--only", "facts", started=False)
    monkeypatch.setattr(run, "stage_trial", lambda: run.state.update(sha="0" * 40) or rehearsal.Outcome("pass", "ok"))
    monkeypatch.setattr(run, "stage_facts", lambda: rehearsal.Outcome("pass", "ok"))
    assert run.execute() == 0
    stages = json.loads((run.work / "result.json").read_text(encoding="utf-8"))["stages"]
    assert [row["status"] for row in stages] == ["pass", *["skipped"] * 4, "pass", *["skipped"] * 6]
    assert "| 3 | 全量测试 | skipped | 按 --only/--skip 没跑 |" in (run.work / "result.md").read_text(encoding="utf-8")


@pytest.mark.skipif(not Path("/tmp").is_dir(), reason="a system without /tmp keeps its own temporary folder")
def test_the_full_suite_runs_with_a_short_temporary_folder_outside_the_sandbox(tmp_path: Path, monkeypatch) -> None:
    """Like a CI runner's /tmp: below a test scheduler's or the work folder's long path (spaces included) some
    tests fail on the path alone. The folder is removed afterwards."""
    rehearsal, run = _rehearsal(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "a scheduler's" / "long temporary folder"))
    seen = {}

    def fake_run(name, argv, **kwargs):
        seen.update(kwargs, folder=Path(kwargs["env"]["TMPDIR"]), existed=Path(kwargs["env"]["TMPDIR"]).is_dir())
        return subprocess.CompletedProcess(argv, 0, "1 passed in 0.1s\n", "")

    monkeypatch.setattr(run, "run", fake_run)
    assert run.stage_full_tests().status == "pass"
    assert seen["sandboxed"] is False and seen["existed"] and not seen["folder"].exists()
    assert seen["folder"].parent == Path("/tmp") and " " not in str(seen["folder"])


SCAN_WITH_A_HIT = """
import json, sys
args = sys.argv[1:]
value = lambda flag: args[args.index(flag) + 1]
with open(value("--json"), "w", encoding="utf-8") as out:
    json.dump({"base": value("--base"), "head": value("--head"), "hits": [
        {"term": "x", "kind": "diff", "where": "a.txt", "text": "x"}], "new_identities": []}, out)
sys.exit(1)
"""


def test_a_second_run_in_the_same_work_folder_reads_nothing_the_first_run_wrote(tmp_path: Path) -> None:
    """Found by the release review: a scan that crashed (exit 1, as for hits) passed on the first run's result."""
    head = _repo(tmp_path / "repo")
    (tmp_path / "words.txt").write_text("x\n", encoding="utf-8")
    scan = tmp_path / "work" / "clone" / "scripts" / "release_scan.py"
    scan.parent.mkdir(parents=True)
    outcomes = []
    for script in (SCAN_WITH_A_HIT, "raise SystemExit(1)"):
        scan.write_text(script, encoding="utf-8")
        _, run = _rehearsal(tmp_path, "--words", str(tmp_path / "words.txt"))
        run.state["sha"] = head
        outcomes.append(run.stage("public_scan")[0])
    assert [outcome.status for outcome in outcomes] == ["pass", "fail"], outcomes
    assert len(list((tmp_path / "work" / "runs").iterdir())) == 2


def _stages(tmp_path: Path, monkeypatch, *only: str) -> tuple[dict, dict]:
    """One run of ``only`` (and the trial commit) on the worktree ``repo``, the draft ``message.txt`` and the word
    list ``words.txt``, in the same work folder each time; the dependency stage passes, the public surface is
    scanned by the candidate's own scripts/release_scan.py. The state and the result the run leaves."""
    rehearsal, run = _rehearsal(tmp_path, "--no-trial-commit", "--message", str(tmp_path / "message.txt"),
                                "--words", str(tmp_path / "words.txt"), "--previous", git(tmp_path / "repo",
                                                                                         "rev-parse", "HEAD").strip(),
                                "--only", *only, started=False)
    monkeypatch.setattr(run, "link_node_modules", lambda: None)  # no dashboard in this repository
    monkeypatch.setattr(run, "stage_dependencies", lambda: rehearsal.Outcome(rehearsal.PASS, "ok"))
    # Each run a minute after the one before, as a rerun comes later: git dates a commit to the second.
    later = f"{1_800_000_000 + 60 * len(list((run.work / 'runs').glob('*')))} +0000"
    env = run.env
    monkeypatch.setattr(run, "env", lambda **extra: env(**{"GIT_AUTHOR_DATE": later, "GIT_COMMITTER_DATE": later,
                                                          **extra}))
    run.execute()
    return (json.loads(run.state_path.read_text(encoding="utf-8")),
            {row["stage"]: row for row in json.loads((run.work / "result.json").read_text(encoding="utf-8"))["stages"]})


def test_a_rejudge_passes_on_no_scan_but_its_own_made_with_the_word_list_as_it_is(tmp_path: Path, monkeypatch) -> None:
    """Re-check of the release process: once a run took the passes of earlier runs of the same commit, a rejudge of
    the dependencies after the word list gained a word still handed out the commit, scanned with the old list. A
    run now passes on nothing it did not run; the rejudge with the scan finds the new word."""
    _account(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    _repo(repo)
    (repo / "scripts").mkdir()
    shutil.copy2(Path(commands.__file__).with_name("release_scan.py"), repo / "scripts")
    git(repo, "add", "-A")
    subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", "scanner"], check=True)
    (repo / "a.txt").write_text("edited\n", encoding="utf-8")
    (tmp_path / "message.txt").write_text("Prepare release for review\n", encoding="utf-8")
    (tmp_path / "words.txt").write_text("synthetic-marker-82\n", encoding="utf-8")
    scanned, stages = _stages(tmp_path, monkeypatch, "dependencies", "public_scan")
    assert commands.scanned_sha(scanned) == scanned["sha"] and "命中 0 处" in stages["public_scan"]["summary"]
    (tmp_path / "words.txt").write_text("synthetic-marker-82\nPrepare release\n", encoding="utf-8")

    rejudged, stages = _stages(tmp_path, monkeypatch, "dependencies")

    assert rejudged["sha"] == scanned["sha"]  # the same input, the same commit, a minute later
    assert rejudged["passed"] == {"trial": rejudged["sha"], "dependencies": rejudged["sha"]}
    assert (stages["public_scan"]["status"], stages["public_scan"]["summary"]) == ("skipped", "按 --only/--skip 没跑")
    with pytest.raises(ValueError, match="没跑通公开面扫描"):
        commands.scanned_sha(rejudged)
    rescanned, stages = _stages(tmp_path, monkeypatch, "dependencies", "public_scan")
    assert commands.scanned_sha(rescanned) == scanned["sha"]
    assert any(line.startswith("[1] Prepare release @") for line in stages["public_scan"]["details"])  # message


def _codex(returncode: int, said: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["codex"], returncode, said, "")


@pytest.mark.parametrize(("codex_run", "status"), [
    (_codex(2, "? Codex is not installed here: the Codex install surface is unverified\n"), "unverified"),
    (_codex(2, "usage: check_codex_isolated_install.py [-h]\n"), "fail"),
    (_codex(0, "ok\n"), "pass")], ids=["no-codex", "usage-error", "checked"])
def test_a_surface_this_machine_cannot_check_is_unverified_with_what_covers_it(
        tmp_path: Path, monkeypatch, codex_run: subprocess.CompletedProcess, status: str) -> None:
    """The summary agrees with the details: a stage whose details mark an item not verified (``?``) is unverified,
    and carries what covers it. Found by the release review: no Codex failed the stage, no zsh passed it."""
    _, run = _rehearsal(tmp_path)
    run.state["sha"] = "0" * 40
    passed = subprocess.CompletedProcess(["lifecycle"], 0, "ok\n", "")
    monkeypatch.setattr(run, "script", lambda name, *args, **kwargs: codex_run if name == "codex-isolated" else passed)
    outcome = run.stage("lifecycle")[0]
    assert outcome.status == status, outcome
    assert ("装了 Codex 的机器上重跑本阶段" in outcome.compensation) == (status == "unverified"), outcome


def _dirty_worktree(repo: Path) -> None:
    """Changes of each kind: a staged deletion, an unstaged one, an edit, an untracked file, an ignored file."""
    for name in ("staged-gone.txt", "gone.txt", ".gitignore"):
        (repo / name).write_text("ignored.txt\n" if name == ".gitignore" else f"{name}\n", encoding="utf-8")
    git(repo, "add", "-A")
    subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", "more"], check=True)
    git(repo, "rm", "-q", "staged-gone.txt")
    (repo / "gone.txt").unlink()
    (repo / "a.txt").write_text("edited\n", encoding="utf-8")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")


def _trial(tmp_path: Path, monkeypatch) -> tuple:
    rehearsal, run = _rehearsal(tmp_path, "--no-trial-commit")
    monkeypatch.setattr(run, "link_node_modules", lambda: None)  # no dashboard in this repository
    return rehearsal, run, run.stage("trial")[0]


def test_the_candidate_of_a_worktree_is_what_git_add_all_sees(tmp_path: Path, monkeypatch) -> None:
    """Found by the release review: a deletion already staged came back in the trial commit. The source's index and
    object store are left as they were."""
    _account(tmp_path, monkeypatch)
    _repo(tmp_path / "repo")
    repo = tmp_path / "repo"
    _dirty_worktree(repo)
    status, objects = git(repo, "status", "--porcelain"), git(repo, "count-objects", "-v")
    _, run, outcome = _trial(tmp_path, monkeypatch)
    assert outcome.status == "pass", outcome
    assert git(run.clone, "ls-tree", "-r", "--name-only", "HEAD").split() == [".gitignore", "a.txt", "new.txt"]
    assert git(run.clone, "show", "HEAD:a.txt") == "edited\n"
    assert (git(repo, "status", "--porcelain"), git(repo, "count-objects", "-v")) == (status, objects)


def test_git_in_the_rehearsal_runs_no_hook_of_the_account(tmp_path: Path, monkeypatch) -> None:
    """Found by the release review: a global ``core.hooksPath`` ran in the trial commit (git called directly, with
    the account's configuration). The commit still names the account's configured author."""
    hooks = tmp_path / "hooks"
    hooks.mkdir(parents=True)
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{tmp_path / 'hook-ran'}'\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _repo(tmp_path / "repo")
    (tmp_path / "repo" / "a.txt").write_text("edited\n", encoding="utf-8")
    _account(tmp_path, monkeypatch, f"[core]\n\thooksPath = {hooks}\n")
    _, run, outcome = _trial(tmp_path, monkeypatch)
    assert outcome.status == "pass", outcome
    assert not (tmp_path / "hook-ran").exists()
    assert git(run.clone, "log", "-1", "--format=%an <%ae>") == "Release Person <release@example.invalid>\n"


def test_the_trial_tag_names_the_account_s_user(tmp_path: Path, monkeypatch) -> None:
    """Found by the v1.19.1 rehearsal: the tag was made without an identity, which git guesses from the host name,
    and cannot on a machine named ``localhost``."""
    _account(tmp_path, monkeypatch)
    _, run, _ = _trial(tmp_path, monkeypatch)
    monkeypatch.setattr(run, "seeds", lambda: ({}, []))
    monkeypatch.setattr(run, "commands", lambda section: "git tag -a v9.9.9 HEAD -m 'v9.9.9 - Test'")
    run.stage("stand_in_release")
    assert "\ntagger Release Person <release@example.invalid> " in git(run.clone, "cat-file", "tag", "v9.9.9")


def _alert(number: int, package: str) -> dict:
    ghsa = f"GHSA-{number:04d}-bbbb-cccc"
    return {"number": number, "state": "open", "dependency": {"package": {"ecosystem": "npm", "name": package}},
            "security_advisory": {"ghsa_id": ghsa, "summary": f"{package} issue", "severity": "high", "cwes": []},
            "security_vulnerability": {"severity": "high"}}


def _audited(tmp_path: Path, monkeypatch, *judge: str, requirement: str = "aiosqlite>=0.22.1",
             found: tuple[str, ...] = ()) -> tuple:
    """The dependency stage of a candidate requiring ``requirement``, its audits fetched in this run by stand-ins
    for npm, gh and pip-audit that answer as those tools do: one paged high alert on a dev tool (eslint), and
    pip-audit's report on the requirements it was given, ``found`` naming the vulnerable versions."""
    clone = tmp_path / "work" / "clone"
    (clone / "scripts").mkdir(parents=True)
    (clone / "dashboard").mkdir()
    shutil.copy2(script_module("dependency_triage").__file__, clone / "scripts")
    (clone / "dashboard" / "package-lock.json").write_text(json.dumps({"packages": {
        "": {"name": "dashboard"}, "node_modules/eslint": {"dev": True}}}), encoding="utf-8")
    (clone / "pyproject.toml").write_text(f'[project]\nname = "x"\ndependencies = ["{requirement}"]\n',
                                          encoding="utf-8")
    _, run = _rehearsal(tmp_path, *judge)
    git(tmp_path / "repo", "remote", "add", "public", "https://github.com/example/public.git")
    run.state["sha"] = "0" * 40
    real, audited = run.run, []

    def fetch(name: str, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        answers = {"npm-audit": json.dumps({"auditReportVersion": 2, "vulnerabilities": {}}),
                   "dependabot": json.dumps([_alert(1, "eslint")]) + "\n" + json.dumps([])}
        if name == "pip-audit":
            pins = Path(argv[argv.index("-r") + 1]).read_text(encoding="utf-8").split()
            audited.extend(pins)
            report = [{"name": pin.split(">=")[0], "version": pin.split(">=")[1],
                       "vulns": [{"id": "PYSEC-0000-1", "aliases": []}] if pin.split(">=")[1] in found else []}
                      for pin in pins]
            Path(argv[argv.index("--output") + 1]).write_text(json.dumps({"dependencies": report}), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 1 if any(dep["vulns"] for dep in report) else 0, "", "")
        if name in answers:
            return subprocess.CompletedProcess(argv, 0, answers[name], "")
        return real(name, argv, **kwargs)

    monkeypatch.setattr(run, "run", fetch)
    return run.stage("dependencies")[0], audited


@pytest.mark.parametrize("judged", [False, True], ids=["unjudged", "judged"])
def test_the_dependency_verdict_reads_every_page_and_rechecks_human_judgments(tmp_path: Path, monkeypatch,
                                                                             judged: bool) -> None:
    """Found by the release review: paged alerts were taken for unreadable, and a judgment given to the triage by
    hand could not change the stage. The alerts are read by the triage's own parser; the judgment is passed on,
    re-checked from the alerts, and named in the result."""
    outcome, _ = _audited(tmp_path, monkeypatch, *(["--judge", "GHSA-0001-bbbb-cccc=other"] if judged else []))
    assert outcome.status == ("pass" if judged else "fail"), outcome
    named = [line for line in outcome.details if line.startswith("按人工判定（--judge）定级：")]
    assert len(named) == judged, outcome
    assert all(line.split("：", 1)[1].startswith("ok ") and " GHSA-0001-bbbb-cccc npm:eslint high judged other: "
               in line for line in named), named


def test_a_rejudge_audits_the_candidate_as_it_is_now(tmp_path: Path, monkeypatch) -> None:
    """Re-check of the release process: the rejudge took the earlier run's audit files, so a candidate whose floor
    moved (aiosqlite 0.22.1 to 0.22.2) passed on an audit of the old version. The files cannot be given any more,
    and the audit of this run is of the candidate's own requirements."""
    rehearsal = script_module("release_rehearsal")
    for flag in ("--npm-audit", "--dependabot", "--pip-audit"):
        with pytest.raises(SystemExit) as exited:
            rehearsal.arguments().parse_args(["--version", "9.9.9", "--previous", "v9.9.8", "--candidate", "HEAD",
                                              flag, str(tmp_path / "old.json")])
        assert exited.value.code == 2

    outcome, audited = _audited(tmp_path, monkeypatch, "--judge", "GHSA-0001-bbbb-cccc=other",
                                requirement="aiosqlite>=0.22.2", found=("0.22.2",))

    assert audited == ["aiosqlite>=0.22.2"]
    assert outcome.status == "fail" and "  aiosqlite 0.22.2: PYSEC-0000-1 []" in outcome.details, outcome


# ---------------------------------------------------------------- release_drill.py (macOS only: copy-on-write cp)

macos = pytest.mark.skipif(sys.platform != "darwin", reason="the upgrade drill runs on macOS only")


def _wal_database(path: Path, rows: int) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("pragma journal_mode=wal")
    connection.execute("pragma wal_autocheckpoint=0")
    connection.execute("create table tasks (id integer primary key, title text)")
    connection.executemany("insert into tasks (title) values (?)", [(f"t{n}",) for n in range(rows)])
    connection.commit()
    return connection


@macos
def test_the_drill_copies_a_live_database_with_what_only_its_log_holds(tmp_path: Path) -> None:
    live = _wal_database(tmp_path / "aiteam.db", 50)  # kept open: the rows are in the log, not the file
    assert (tmp_path / "aiteam.db-wal").stat().st_size > 0
    (tmp_path / "copy").mkdir()
    drill.clone_database(tmp_path / "aiteam.db", tmp_path / "copy" / "aiteam.db")
    assert drill.row_counts(tmp_path / "copy" / "aiteam.db") == {"tasks": 50}
    live.close()


@macos
def test_the_drilled_api_reads_no_session_file(tmp_path: Path) -> None:
    """Found by the v1.19.1 rehearsal: the start filled in calls from this machine's real sessions, and their new
    agents read as rows the migration had added."""
    for name in ("rollout.jsonl", "settings.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    read = "import sys; print(open(sys.argv[1]).read())"
    python = str(Path(sys.executable).resolve())
    runs = [subprocess.run(["sandbox-exec", "-p", drill.profile(tmp_path / "work", 1), python, "-c", read,
                            str(tmp_path / name)], capture_output=True, text=True, check=False)
            for name in ("rollout.jsonl", "settings.json")]
    assert [run.returncode for run in runs] == [1, 0], runs
    assert "PermissionError" in runs[0].stderr


def test_the_drill_copies_again_when_the_log_restarted_meanwhile(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _wal_database(tmp_path / "aiteam.db", 3).close()
    salts = iter([b"one", b"two", b"two", b"two"])  # source before, copy after (differs), then the same twice
    monkeypatch.setattr(drill, "wal_salt", lambda path: next(salts))
    copied = []
    monkeypatch.setattr(drill.subprocess, "run", lambda argv, check: copied.append(argv[-1]))
    (tmp_path / "copy").mkdir()
    drill.clone_database(tmp_path / "aiteam.db", tmp_path / "copy" / "aiteam.db")
    assert [Path(p).name for p in copied] == ["aiteam.db"] * 2  # no log on disk after close: the file, twice


# ---------------------------------------------------------------- check_codex_isolated_install.py


def test_the_isolated_install_stops_on_a_preview_that_writes_outside(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert codex.outside("install preview", f"plan\ndata dir {data}\n", data) == []
    assert codex.outside("install preview", "data dir /somewhere/else\n", data)
    good = f"append {data}/installs.json\n"
    assert codex.outside("update preview", good, data) == []
    assert codex.outside("update preview", good + "append /real/installs.json\n", data) == [
        "append /real/installs.json"]
    assert codex.outside("update preview", "nothing recorded\n", data)
    assert json.dumps(codex.outside("install", "anything", data)) == "[]"
