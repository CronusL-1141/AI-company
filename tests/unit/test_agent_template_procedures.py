"""What the agent templates tell an agent to do has to be doable.

- The researcher's read-only rule must leave room for the write-back its own
  dispatchers require (the ecosystem Stage 0 and Stage 1 briefs), or it stops on
  a conflict while holding the Stage 1 lease.
- The reviewer's snapshot commands must capture a worktree's uncommitted changes
  (modified, deleted and new files) without touching that worktree or its index:
  this repo's builders do not commit.
- The compose command in this repo's builder fill must run from a worktree.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "plugin" / "agents"


def _code_spans(line: str) -> list[str]:
    return re.findall(r"`([^`]+)`", line)


def _git_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    home.mkdir(exist_ok=True)
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), GIT_CONFIG_NOSYSTEM="1")
    return env


def test_researcher_allows_the_writeback_its_dispatchers_require() -> None:
    from aiteam.services.ecosystem_lifecycle import ARCHITECTURE_AGENT_PROMPT
    from aiteam.services.ecosystem_shallow_queue import SHALLOW_AGENT_PROMPT

    researcher = (SHIPPED / "researcher.md").read_text(encoding="utf-8")
    for prompt in (SHALLOW_AGENT_PROMPT, ARCHITECTURE_AGENT_PROMPT):
        assert "(researcher)" in prompt
        assert re.search(r"ecosystem_apply_\w+", prompt)
    assert "不写任何库" not in researcher
    assert "`ecosystem_apply_*`" in researcher and "属于交卷" in researcher
    assert "按派工书回写，不另存报告" in researcher
    assert "回写和存报告库都做" in researcher  # the brief may ask for both
    # Stage 0 runs a named, version-pinned tool through npx: authorised by the brief, not a conflict.
    assert re.search(r"npx -y [\w.-]+@\d+\.\d+\.\d+", SHALLOW_AGENT_PROMPT)
    assert "派工书没点名的第三方代码" in researcher


def test_reviewer_snapshot_commands_capture_uncommitted_work_untouched(tmp_path: Path) -> None:
    line = next(line for line in (SHIPPED / "reviewer.md").read_text(encoding="utf-8").splitlines()
                if "GIT_INDEX_FILE" in line)
    snapshot, export, review = [s for s in _code_spans(line) if "git" in s]
    env = _git_env(tmp_path / "home")
    author = tmp_path / "author"
    author.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(author), *args], check=True, capture_output=True,
                              text=True, env=env).stdout

    (author / "kept.txt").write_text("v1\n", encoding="utf-8")
    (author / "gone.txt").write_text("bye\n", encoding="utf-8")
    (author / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD").strip()
    (author / "kept.txt").write_text("v2\n", encoding="utf-8")
    (author / "gone.txt").unlink()
    (author / "new.txt").write_text("fresh\n", encoding="utf-8")
    (author / "ignored.log").write_text("noise\n", encoding="utf-8")
    git("add", "kept.txt")  # a staged change alongside unstaged ones
    status_before = git("status", "--porcelain=v1")
    index_path = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    index_before = index_path.read_bytes()

    out = tmp_path / "probe"
    out.mkdir()
    script = "; ".join([
        snapshot.replace("<作者工作树>", f'"{author}"'),
        export.replace("<作者工作树>", f'"{author}"').replace("<目录>", f'"{out}"'),
        review.replace("<作者工作树>", f'"{author}"').replace("<底座>", base) + " --name-status",
    ])
    diff = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True, env=env).stdout

    assert sorted(p.name for p in out.iterdir()) == [".gitignore", "kept.txt", "new.txt"]
    assert (out / "kept.txt").read_text(encoding="utf-8") == "v2\n"
    assert sorted(diff.split("\n")[:-1]) == ["A\tnew.txt", "D\tgone.txt", "M\tkept.txt"]
    assert git("status", "--porcelain=v1") == status_before
    assert index_path.read_bytes() == index_before


def test_compose_command_in_this_repos_builder_fill_runs_from_a_worktree() -> None:
    fill = (ROOT / ".claude" / "agent-slots" / "builder.md").read_text(encoding="utf-8")
    command = next(s for line in fill.splitlines() for s in _code_spans(line) if "agents compose" in s)
    result = subprocess.run(["bash", "-c", f"{command} --check"], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "份项目合成版与合成结果一致" in result.stdout
