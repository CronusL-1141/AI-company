"""The rehearsal's own parts: the generated release commands (release_commands.py), the real-folder
guard (release_rehearsal.Guard), the database copy of the upgrade drill (release_drill.py) and the
preview checks of the isolated Codex install (check_codex_isolated_install.py). Each stage end to end
is covered by the fault-injection acceptance of the release process design, not here."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import GIT, git, script_module

commands = script_module("release_commands")
drill = script_module("release_drill")
codex = script_module("check_codex_isolated_install")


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


def _rehearsal(tmp_path: Path, *extra: str):
    rehearsal = script_module("release_rehearsal")
    _repo(tmp_path / "repo")
    args = rehearsal.arguments().parse_args(["--version", "9.9.9", "--previous", "v9.9.8", "--worktree",
                                              str(tmp_path / "repo"), "--workdir", str(tmp_path / "work"),
                                              "--no-sandbox", "--data-dir", str(tmp_path / "data"), *extra])
    run = rehearsal.Rehearsal(args)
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
    rehearsal, run = _rehearsal(tmp_path, "--only", "facts")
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
