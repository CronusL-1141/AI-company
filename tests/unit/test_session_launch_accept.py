"""Scenarios for the maintainer's print-only command-line plan."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "session_launch_accept.py"


@pytest.fixture
def show_plan(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "unexpected-call"
    for name in ("aiteam", "claude", "codex", "curl", "git", "kill", "mktemp", "open", "orca", "sqlite3"):
        command = fake_bin / name
        command.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$UNEXPECTED_CALL"\nexit 97\n', encoding="utf-8")
        command.chmod(0o700)

    def run(*args):
        env = {
            "HOME": str(home),
            "PATH": str(fake_bin),
            "TMPDIR": str(tmp_path),
            "UNEXPECTED_CALL": str(calls),
            "PYTHONIOENCODING": "utf-8",
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env, cwd=tmp_path, check=False, capture_output=True, encoding="utf-8", timeout=10,
        )
        assert not calls.exists()
        assert list(home.iterdir()) == []
        return proc

    return run


def test_default_plan_prints_all_maintainer_checks_without_creating_paths(show_plan, tmp_path):
    # Given a scratch directory and a project path with shell metacharacters
    project = tmp_path / "项目 'quoted' $(should-not-run)"
    scratch = tmp_path / "launch evidence"
    # When the maintainer invokes the script at its default entry point
    proc = show_plan("--project-dir", str(project), "--temp-dir", str(scratch))
    # Then all checks are printed, the paths round-trip as single shell words, and no files are created
    assert proc.returncode == 0, proc.stderr
    assert "只打印" in proc.stdout
    for section, count in [("L0-", 6), ("B", 8), ("C", 3)]:
        for number in range(1, count + 1):
            assert any(line.startswith(f"{section}{number} ") for line in proc.stdout.splitlines())
    for name, path in [("PROJECT_DIR", project), ("ACCEPT_DIR", scratch)]:
        assignment = next(line for line in proc.stdout.splitlines() if line.startswith(name + "="))
        assert shlex.split(assignment) == [f"{name}={path}"]
        assert not path.exists()


@pytest.mark.parametrize(
    ("section", "starts_with", "evidence"),
    [
        ("l0", "L0-1", ("UserPromptSubmit", "orca repo list --json", "open -g -a Terminal", "env -i")),
        ("b", "B1", ("orca_dir_unregistered", "channel_send(", "kill -KILL", "arrived", "TCC.db")),
        ("c", "C1", ("install.py --update", "codex_adapter.py update", "git switch --detach", "record ")),
    ],
    ids=["preflight", "live-sessions", "lifecycle"],
)
def test_maintainer_can_print_one_stage_with_its_commands(show_plan, section, starts_with, evidence):
    # Given the maintainer is ready to verify only one stage
    # When requesting that stage by CLI
    proc = show_plan("--section", section, "--port", "18765")
    # Then only its checklist prints, with the commands and criteria needed to run it
    assert proc.returncode == 0, proc.stderr
    headings = {line.split()[0] for line in proc.stdout.splitlines() if line.startswith(("L0-1 ", "B1 ", "C1 "))}
    assert headings == {starts_with}
    assert all(item in proc.stdout for item in evidence)
    assert "mktemp -d" in proc.stdout
    assert ("API_PORT=18765" in proc.stdout) == (section != "l0")


@pytest.mark.parametrize("option", ["--execute", "--send", "--apply"])
def test_cli_has_no_mode_that_executes_the_printed_actions(show_plan, option):
    # Given an attempted execution flag
    # When invoking the maintainer's entry point
    proc = show_plan(option)
    # Then argument parsing rejects the flag before printing or executing the plan
    assert proc.returncode == 2
    assert option in proc.stderr
    assert proc.stdout == ""


@pytest.mark.skipif(os.name != "posix", reason="macOS probes use a POSIX login shell")
@pytest.mark.parametrize("assignment", ["CODEX_LINE", "CLAUDE_LINE"])
def test_printed_orca_command_preserves_final_newlines_with_standins(show_plan, tmp_path, assignment):
    plan = show_plan("--section", "l0")
    definitions = [line for line in plan.stdout.splitlines()
                   if line.strip().startswith(("READ_FIRST=", f"{assignment}="))]
    assert len(definitions) == 2
    # Only expand the quoted assignments. No Orca command or real host can run.
    env = {"PATH": "", "HOME": str(tmp_path), "ACCEPT_DIR": str(tmp_path), "CC_SESSION": "test", "MARKER": "test"}
    rendered = subprocess.run(
        ["/bin/sh", "-c", "\n".join(definitions) + f'\nprintf %s "${assignment}"'],
        env=env, check=True, capture_output=True, text=True, timeout=5,
    )
    body = "Header\n\t'示例' $(echo unchanged).\n\n".encode()
    (tmp_path / "first-prompt.txt").write_bytes(body)
    standins = 'codex() { printf %s "$1"; }\nclaude() { printf %s "$3"; }\n'
    receipt = subprocess.run(
        ["/bin/sh", "-c", standins + rendered.stdout], env=env, check=True, capture_output=True, timeout=5,
    )
    assert receipt.stdout == body
