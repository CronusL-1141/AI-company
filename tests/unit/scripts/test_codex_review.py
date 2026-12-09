"""The Codex review wrapper feeds the brief on standard input and stops a run that never
starts (scripts/codex_review.py). A stand-in ``codex`` on PATH plays the four outcomes."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "codex_review.py"
FAKE = f'''#!{sys.executable}
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
(here / "pid").write_text(str(os.getpid()))
mode = os.environ["FAKE_CODEX_MODE"]
print("Reading additional input from stdin...", flush=True)
if mode == "hang":
    time.sleep(60)  # a brief given as an argument: waits on stdin that never closes
stdin = sys.stdin.read()
(here / "call.json").write_text(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}))
print("OpenAI Codex v0.0.0\\n--------\\nworkdir: x", flush=True)
if mode == "slow":
    time.sleep(60)
if mode in ("ok", "fail"):
    out = sys.argv[sys.argv.index("-o") + 1]
    Path(out).write_text("verdict: no blocking finding\\n")
sys.exit(3 if mode == "fail" else 0)
'''


@pytest.fixture()
def setup(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(FAKE, encoding="utf-8")
    fake.chmod(0o755)
    tree = tmp_path / "tree"
    tree.mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("# 审查书\n只读核对。\n", encoding="utf-8")
    return bin_dir, tree, brief, tmp_path / "result.md"


def _argv(tree: Path, brief: Path, out: Path, *extra: str) -> list[str]:
    return [sys.executable, str(SCRIPT), "--tree", str(tree), "--brief", str(brief), "--out", str(out), *extra]


def _env(bin_dir: Path, mode: str) -> dict[str, str]:
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_CODEX_MODE": mode}


def _run(setup, mode: str, *extra: str) -> subprocess.CompletedProcess[str]:
    bin_dir, tree, brief, out = setup
    return subprocess.run(_argv(tree, brief, out, *extra), env=_env(bin_dir, mode), capture_output=True,
                          text=True, timeout=60)


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_brief_goes_in_on_standard_input_in_the_one_working_form(setup):
    bin_dir, tree, brief, out = setup
    result = _run(setup, "ok")
    assert result.returncode == 0, result.stdout + result.stderr
    call = json.loads((bin_dir / "call.json").read_text())
    assert call["argv"] == ["exec", "-s", "read-only", "-C", str(tree.resolve()), "-o", str(out.resolve()), "-"]
    assert call["stdin"] == brief.read_text(encoding="utf-8")
    assert "Codex started (pid" in result.stdout and "ended with status 0" in result.stdout
    assert "OpenAI Codex v0.0.0" in out.with_suffix(".run.log").read_text()


def test_a_run_without_the_version_header_is_stopped_and_reported(setup):
    """On a loaded machine the stand-in may be stopped before it prints anything; either way the
    run is reported and nothing is left running."""
    bin_dir, *_ = setup
    result = _run(setup, "hang", "--start-timeout", "0.5")
    assert result.returncode == 1
    assert "did not start: no version header" in result.stderr
    if (bin_dir / "pid").exists():
        assert _gone(int((bin_dir / "pid").read_text()))


@pytest.mark.parametrize(("mode", "status", "message"), [
    ("no-conclusion", 1, "ended without a conclusion"),
    ("fail", 3, ""),
], ids=["no-conclusion", "codex-failed"])
def test_the_status_is_codexs_and_a_missing_conclusion_fails(setup, mode, status, message):
    result = _run(setup, mode)
    assert result.returncode == status, result.stdout + result.stderr
    assert message in result.stderr


def test_stopping_the_wrapper_stops_codex(setup):
    bin_dir, tree, brief, out = setup
    wrapper = subprocess.Popen(_argv(tree, brief, out), env=_env(bin_dir, "slow"), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        assert "Codex started" in wrapper.stdout.readline()
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=30) == 128 + signal.SIGTERM
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
    assert _gone(int((bin_dir / "pid").read_text()))


@pytest.mark.parametrize("case", ["existing-out", "empty-brief", "custom-log"])
def test_arguments_are_checked_before_anything_runs(setup, case):
    bin_dir, tree, brief, out = setup
    extra: tuple[str, ...] = ()
    if case == "existing-out":
        out.write_text("old verdict\n")
    elif case == "empty-brief":
        brief.write_text("")
    else:
        extra = ("--log", str(out.parent / "missing-folder" / "run.log"))
    result = _run(setup, "ok", *extra)
    assert result.returncode == 2
    assert not (bin_dir / "call.json").exists()
