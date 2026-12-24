"""The session record at process level (docs/session-brief-slim-design.md §10.3.9).

Real hook scripts in subprocesses, as the hosts run them, against a fake API that
answers per route and validates notice requests with the production model. Each
path (Claude Code start and prompt, Codex start and prompt) meets each of its
requests failing once (an HTTP 503, an error) and the whole API refusing once;
every case checks the output, the record read back from disk and the time taken.
A prompt case runs after a start the API missed, so it owes both items. Also here:
a start and a prompt at once, and a start that v1.17.1 left owed.
"""

from __future__ import annotations

import importlib.machinery
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiteam.api.routes.context import ContextResolveResponse

from ._notice_fakes import (
    PLUGIN_HOOKS,
    REFUSAL_IS_SLOW,
    REFUSED_URL,
    ROOT,
    FakeApi,
    data_dir,
    hook_env,
    output,
    run_hook,
)

CODEX = "../harness/codex/hooks/"
MEMORY = "PROCESS-DIRECTION-MEMORY"
COUNTS = "=== 任务墙：未关 2 条（明细、最近动静与最优先 5 条用 task_list_project） ===\n  进行中 1"
LINE = "[AI Team OS] 有 1 项等你决定，最新：选库。对 Claude 说「列出待决事项」"
CC_HEAD = "[AI Team OS] 项目「proc」。协议："
STARTING = "[AI Team OS] OS 服务正在启动（MCP 会自动拉起，通常几秒）"
# What each path runs: script, argv, payload fields.
PATHS = {
    "cc-start": ("session_bootstrap.py", (), {"source": "startup", "hook_event_name": "SessionStart"}),
    "cc-prompt": ("channel_unread.py", ("leader-cc",), {"prompt": "hi", "hook_event_name": "UserPromptSubmit"}),
    "codex-start": (CODEX + "session_bootstrap_codex.py", (), {"source": "startup",
                                                                "hook_event_name": "SessionStart"}),
    "codex-prompt": (CODEX + "channel_unread_codex.py", ("leader-codex",),
                     {"prompt": "hi", "hook_event_name": "UserPromptSubmit"}),
}
# The time a prompt may take, start to exit (the hosts kill it later: 5s and 3s).
PROMPT_LIMIT_S = {"cc-prompt": 4.5, "codex-prompt": 1.5 + 0.5}  # Codex: its 1.5s budget plus interpreter start


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


def _serve(api: FakeApi, home: Path) -> None:
    api.routes.update({
        ("POST", "/api/context/resolve"): lambda _: (200, ContextResolveResponse(
            project_id="p1", project_name="proc", root_path=str(home), created=False).model_dump()),
        ("GET", "/api/projects/p1/task-wall/digest"): lambda _: (200, {"counts_text": COUNTS}),
        ("GET", "/api/memories"): lambda _: (200, {"data": [{"kind": "constraint", "content": MEMORY}]}),
    })
    api.pending = [{"language": "zh", "user_text": LINE, "model_text": "NOTE", "delivery_ids": ["d-1"],
                    "project_id": "p1"}]


def _fail(api: FakeApi, item: str) -> None:
    """Make one request answer 503: the ledger, the session's placement or the direction memories."""
    if item == "ledger":
        api.pending_status = 503
    else:
        route = ("POST", "/api/context/resolve") if item == "locate" else ("GET", "/api/memories")
        api.routes[route] = lambda _: (503, {"detail": "busy"})


def _run(path: str, home: Path, url: str, session: str = "s") -> tuple[dict, float]:
    script, argv, fields = PATHS[path]
    started = time.monotonic()
    result = run_hook(script, {"session_id": session, "cwd": str(home), **fields}, hook_env(home, url), *argv,
                      cwd=home)
    elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    return output(result.stdout), elapsed


def _record(home: Path, host: str) -> dict:
    (path,) = (data_dir(home) / "brief-state").glob(f"{host}.*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _context(document: dict) -> str:
    return document.get("hookSpecificOutput", {}).get("additionalContext", "")


# (path, item) -> (the user line, memories in the context, start still owed, misses, brief recorded)
EXPECTED = {
    ("cc-start", "ledger"): ("", True, True, (0, 0), True),
    ("cc-start", "locate"): (STARTING, False, True, (0, 0), False),
    ("cc-start", "memories"): (LINE, False, False, (0, 0), False),
    ("cc-start", "refused"): (STARTING, False, True, (0, 0), False),
    ("cc-prompt", "ledger"): ("", True, True, (1, 0), True),
    ("cc-prompt", "locate"): (LINE, False, False, (0, 1), False),
    ("cc-prompt", "memories"): (LINE, False, False, (0, 1), False),
    ("cc-prompt", "refused"): ("", False, True, (0, 0), False),
    ("codex-start", "ledger"): ("", True, True, (0, 0), True),
    ("codex-start", "memories"): (LINE, False, False, (0, 0), False),
    ("codex-start", "refused"): (STARTING, False, True, (0, 0), False),
    ("codex-prompt", "ledger"): ("", True, True, (1, 0), True),
    ("codex-prompt", "memories"): (LINE, False, False, (0, 1), False),
    ("codex-prompt", "refused"): ("", False, True, (0, 0), False),
}


@pytest.mark.parametrize(("path", "item"), [
    pytest.param(path, item, id=f"{path}-{item}", marks=[REFUSAL_IS_SLOW] if item == "refused" else [])
    for path, item in EXPECTED])
def test_each_path_meets_each_request_failing_once(home, path, item, production_limits):
    host = path.split("-")[0]
    session = f"{path}-{item}"
    with FakeApi() as api:
        _serve(api, home)
        if path.endswith("prompt"):  # a start the API missed: both items owed
            _run(path.replace("prompt", "start"), home, REFUSED_URL, session)
        if item != "refused":
            _fail(api, item)
        document, elapsed = _run(path, home, REFUSED_URL if item == "refused" else api.url, session)
    line, memories, owed, misses, recorded = EXPECTED[path, item]
    assert document.get("systemMessage", "") == line, document
    assert (MEMORY in _context(document)) is memories, _context(document)
    record = _record(home, host)
    assert (record["start"] is not None) is owed
    assert (record["misses"]["ledger"], record["misses"]["brief"]) == misses
    assert (record["memories"] is not None) is recorded
    if host == "cc":
        assert (record["project"] == "p1") is (recorded or (path, item) == ("cc-start", "memories"))
        assert (CC_HEAD in _context(document)) is (recorded or (path, item) == ("cc-start", "memories"))
    if path in PROMPT_LIMIT_S:
        assert elapsed < PROMPT_LIMIT_S[path], f"{elapsed:.2f}s"


@pytest.mark.parametrize("host", ["cc", "codex"])
def test_a_start_and_a_prompt_at_once_leave_one_whole_record(home, host):
    """The start of a turn and its first prompt run together: no output is lost, nothing is owed after."""
    start_script, start_argv, start_fields = PATHS[f"{host}-start"]
    prompt_script, prompt_argv, prompt_fields = PATHS[f"{host}-prompt"]
    with FakeApi() as api:
        _serve(api, home)
        env = hook_env(home, api.url)
        runs = [subprocess.Popen([sys.executable, str(PLUGIN_HOOKS / script), *argv], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                 env=env, cwd=home)
                for script, argv in ((start_script, start_argv), (prompt_script, prompt_argv))]
        for run, fields in zip(runs, (start_fields, prompt_fields), strict=True):
            run.stdin.write(json.dumps({"session_id": "turn", "cwd": str(home), **fields}))
            run.stdin.close()
        outputs = [output(run.stdout.read()) for run in runs]
        for run in runs:
            assert run.wait(timeout=30) == 0, run.stderr.read()
        assert any(MEMORY in _context(document) for document in outputs)
        _run(f"{host}-prompt", home, api.url, "turn")
    record = _record(home, host)
    assert record["start"] is None and record["memories"] is not None
    assert record["misses"] == {"ledger": 0, "brief": 0}


def _v1171():
    """The user_notice of v1.17.1 (the fixture): its real mark_start_owed writes the F1 file."""
    path = ROOT / "tests" / "fixtures" / "hooks" / "user_notice-1.17.1.py.txt"
    loader = importlib.machinery.SourceFileLoader("user_notice_v1171_process", str(path))
    module = type(sys)(loader.name)
    module.__file__ = str(path)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize("host", ["cc", "codex"])
def test_a_start_v1171_left_owed_is_brought_by_the_first_prompt(home, host):
    """Upgrade (§10.3.7): the F1 file v1.17.1 wrote is read in, its start brought, the file gone."""
    old = _v1171()
    data_dir(home).mkdir(exist_ok=True)
    old.STATE_DIR_OVERRIDE = str(data_dir(home))  # the data directory the hook processes resolve
    old.mark_start_owed(host, "upgraded", "resume")
    (f1,) = (data_dir(home) / "start-owed").glob(f"{host}.*.json")
    with FakeApi() as api:
        _serve(api, home)
        document, _ = _run(f"{host}-prompt", home, api.url, "upgraded")
        body = api.pending_bodies()[0]
    assert (body["event"], body["source"]) == ("SessionStart", "resume")
    assert document["systemMessage"] == LINE
    assert MEMORY in _context(document), "no record: the brief is owed too"
    assert not f1.exists()
    record = _record(home, host)
    assert record["start"] is None and record["memories"] is not None


SUB_AGENT = {"agent_id": "a5d1f1e8663e64eaa", "agent_type": "builder"}


@pytest.mark.parametrize("served", [True, pytest.param(False, marks=REFUSAL_IS_SLOW)], ids=["served", "refused"])
def test_a_sub_agent_starting_again_after_its_compaction_is_not_the_session(home, served, production_limits):
    """It comes under its session's id; the session's record, facts and notices are left as they are."""
    def kept() -> dict[str, bytes]:
        return {str(path.relative_to(home)): path.read_bytes() for path in sorted(data_dir(home).rglob("*"))
                if path.is_file()}

    with FakeApi() as api:
        _serve(api, home)
        api.routes[("GET", "/api/agents/whoami")] = lambda _: (
            200, {"found": True, "agent_id": "row-of-builder", "team_id": "team-1"})
        _run("cc-start", home, api.url)
        before, told = kept(), len(api.pending_bodies())
        script, _, fields = PATHS["cc-start"]
        result = run_hook(script, {"session_id": "s", "cwd": str(home), **fields, "source": "compact", **SUB_AGENT},
                          hook_env(home, api.url if served else REFUSED_URL), cwd=home)
        assert kept() == before and len(api.pending_bodies()) == told
    document = output(result.stdout)
    context = _context(document)
    assert list(document) == ["hookSpecificOutput"], "no line for the user"
    assert "你的 OS 身份" in context and "builder" in context and CC_HEAD not in context and COUNTS not in context
    assert (MEMORY in context) is served and ("row-of-builder" in context) is served


def test_a_session_of_an_agent_type_is_a_session(home):
    """`claude --agent builder` names the type and no agent_id."""
    with FakeApi() as api:
        _serve(api, home)
        script, _, fields = PATHS["cc-start"]
        result = run_hook(script, {"session_id": "s", "cwd": str(home), **fields, "agent_type": "builder"},
                          hook_env(home, api.url), cwd=home)
    assert CC_HEAD in _context(output(result.stdout)) and _record(home, "cc")["gen"] == 1
