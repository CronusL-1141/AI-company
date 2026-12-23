"""The session brief's task-wall block when the API cannot give the usable counts.

The block is the counts the API rendered (counts_text; test_task_wall_digest_e2e
pins the byte-for-byte case against a real server). Here the other side: an API
from before counts_text (its digest's first three lines stand in), an API without
the endpoint (an old API behind a new hook), one too slow for the 2-second budget,
and a server that sends raw, hostile or oversized lines. Each ends in the counts,
one fallback line or cleaned, bounded lines, never in a lost brief.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aiteam.hooks import brief_text
from aiteam.hooks.hook_core import _sanitize_inline
from aiteam.loop.task_wall_engine import build_task_wall_digest, digest_payload, render_digest_counts
from aiteam.types import Task, TaskStatus

from ._notice_fakes import FakeApi, hook_env, output, run_hook

FALLBACK = "任务墙摘要取不到，用 task_list_project 查看"


def _serve(api: FakeApi, home: Path, digest=None) -> None:
    api.routes.update({
        ("GET", "/api/projects"): lambda _: (200, {"data": [{"id": "p1", "root_path": str(home)}]}),
        ("GET", "/api/leader-briefings"): lambda _: (200, {"items": [], "total": 0}),
        ("POST", "/api/context/resolve"): lambda _: (200, {"project_id": "p1", "project": {"id": "p1"}}),
        ("GET", "/api/memories"): lambda _: (200, {"data": []}),
    })
    if digest is not None:
        api.routes[("GET", "/api/projects/p1/task-wall/digest")] = digest


def _briefing(home: Path, api: FakeApi) -> str:
    result = run_hook("session_bootstrap.py", {"session_id": "s1", "source": "startup", "cwd": str(home)},
                      hook_env(home, api.url), cwd=home)
    assert result.returncode == 0, result.stderr
    return output(result.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


def test_an_api_without_the_endpoint_gets_one_line(home):
    with FakeApi() as api:
        _serve(api, home)
        briefing = _briefing(home, api)
    assert FALLBACK in briefing.split("\n")
    assert "协议：有可交接进展用 task_memo_add" in briefing, "the rest of the briefing is intact"


def test_an_api_from_before_the_counts_lends_its_digest_count_lines(home):
    """Version skew: a new hook on the last release's API, which sends the whole digest only.

    The release's own renderer makes that text; the brief keeps its two count lines
    under the counts header, never the old header that announces rows not shown.
    """
    now = datetime.now(UTC)
    tasks = [Task(title="ROW-TITLE", status=status, created_at=now - timedelta(days=2))
             for status in (TaskStatus.RUNNING, TaskStatus.PENDING)]
    digest = build_task_wall_digest("p1", tasks, [], now)
    old_api = {key: value for key, value in digest_payload(digest).items() if key != "counts_text"}
    with FakeApi() as api:
        _serve(api, home, lambda _: (200, old_api))
        briefing = _briefing(home, api)
    assert render_digest_counts(digest) in briefing, "what a current API would have sent"
    assert "下列其中" not in briefing and "ROW-TITLE" not in briefing


def test_a_digest_slower_than_the_budget_gets_one_line(home, production_limits):
    def slow(_body):
        time.sleep(2.5)
        return 200, {"text": "=== 任务墙：too late ==="}

    with FakeApi() as api:
        _serve(api, home, slow)
        started = time.monotonic()
        briefing = _briefing(home, api)
    assert FALLBACK in briefing.split("\n") and "too late" not in briefing
    assert time.monotonic() - started < 10


def test_a_body_without_text_gets_one_line(home):
    with FakeApi() as api:
        _serve(api, home, lambda _: (200, {"open_total": 3}))
        assert FALLBACK in _briefing(home, api).split("\n")


def test_raw_lines_are_cleaned_one_by_one_and_keep_their_indent():
    raw = "=== 任务墙\u202e：x ===\n  进行中 1（短1）\x07\n\n    [high/short]  two  spaces\u200b #abc\n" + "L" * 500
    assert brief_text.digest_lines(_sanitize_inline, raw) == [
        "=== 任务墙 ：x ===",
        "  进行中 1（短1）",
        "    [high/short] two spaces #abc",
        "L" * 200,
    ]


def test_the_fuse_bounds_a_flooding_server():
    flood = "\n".join(f"  line {i:04d} " + "x" * 90 for i in range(500))
    lines = brief_text.digest_lines(_sanitize_inline, flood)
    assert sum(len(line) + 1 for line in lines) <= brief_text._DIGEST_FUSE + 1
    assert lines[0].startswith("  line 0000") and len(lines) < 30


@pytest.mark.parametrize("text", [None, "", "   \n\u200b\n", 42], ids=["none", "empty", "blank", "number"])
def test_nothing_usable_is_the_fallback_line(text):
    assert brief_text.digest_lines(_sanitize_inline, text) == [FALLBACK]
