"""workflow_reminder: latency, guard order and shared-state safety.

These run the real hook file as Claude Code does (a fresh interpreter, JSON on
stdin, event name in argv) against an in-process fake OS API, with HOME pointed
at a temp dir so nothing touches the real supervisor-state.json or the real API.

What is pinned down here, each measured end to end before the fix:
  A. project resolve is cached per realpath(cwd), and only a named Agent
     dispatch (the task-wall check) resolves at all - every other call makes no
     HTTP request.
  B. local guards (S3-S5) answer before any HTTP - with the API stalled, a
     blocking verdict used to wait behind 6+ requests and get killed by Claude
     Code at 5s, which lets the tool run unblocked.
  C. S4 has a process deadline - a chain of teardown probes used to outlive the
     5s limit (single git timeouts were 5s/8s), i.e. teardown ran unassessed.
  D. concurrent writers never tear supervisor-state.json and never wipe what
     other sessions recorded (session buckets, S5 claims). There is deliberately
     no lock file, so an update may still be lost under heavy contention; the
     tests pin "no collapse", not exactness.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest
from testlib import BACKGROUND_E2E_LINE, PATCH_AND_TEST_LINE, serve_in_background

import aiteam.hooks.workflow_reminder as wr

HOOK = wr.__file__


# ---------------------------------------------------------------------------
# Fake OS API
# ---------------------------------------------------------------------------


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False  # stalled handlers must not hold up teardown


class _FakeApi:
    """Records every request; `delay` stalls each one (an API whose loop is stuck)."""

    def __init__(self, delay: float = 0.0, projects: dict[str, str] | None = None,
                 team_tasks: list[dict] | None = None):
        self.delay = delay
        self.projects = projects or {}
        self.team_tasks = team_tasks if team_tasks is not None else []
        self.log: list[dict] = []
        self._lock = threading.Lock()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with api._lock:
                    api.log.append({
                        "method": self.command,
                        "path": self.path.split("?")[0],
                        "project": self.headers.get("X-Project-Id") or "",
                        "body": json.loads(body) if body else None,
                    })
                if api.delay:
                    time.sleep(api.delay)
                payload = api._route(self.command, self.path.split("?")[0], body)
                raw = json.dumps(payload).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass  # the hook gave up on a stalled request

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler dispatch names
                self._serve()

            def do_POST(self):  # noqa: N802
                self._serve()

            def do_PUT(self):  # noqa: N802
                self._serve()

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _route(self, method: str, path: str, body: bytes) -> dict:
        if path == "/api/context/resolve":
            cwd = json.loads(body).get("cwd", "")
            pid = self.projects.get(os.path.realpath(cwd), "proj-A")
            return {"project_id": pid, "project_name": "", "root_path": "", "created": False}
        if path == "/api/teams":
            return {"data": [{"id": "t1", "name": "team-a", "status": "active", "project_id": "proj-A"}]}
        if path == "/api/teams/t1/tasks":
            return {"data": self.team_tasks}
        if path.endswith("/tasks/running-count"):
            return {"count": 1}
        if path.endswith("/task-wall"):
            return {"wall": {"short": [{"id": "k1", "status": "running", "title": "hook latency diag"}]},
                    "stats": {"by_status": {"running": 1}}}
        return {}

    def resolves(self, cwd=None) -> list[dict]:
        with self._lock:
            hits = [r for r in self.log if r["path"] == "/api/context/resolve"]
        if cwd is not None:
            hits = [r for r in hits if os.path.realpath(r["body"]["cwd"]) == os.path.realpath(str(cwd))]
        return hits

    def __enter__(self):
        serve_in_background(self.server)
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _env(home, api_url: str, path_prefix: str | None = None) -> dict:
    # An installed machine: the data directory exists (run time never creates it).
    os.makedirs(os.path.join(str(home), ".aiteam"), exist_ok=True)
    env = dict(os.environ, HOME=str(home), AITEAM_API_URL=api_url)
    env.pop("CLAUDE_PLUGIN_ROOT", None)  # never take the plugin-yield path
    if path_prefix:
        env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")
    return env


def _run_hook(event: str, payload: dict, cwd, env: dict, timeout: float = 30.0):
    """Run the hook once. Returns (returncode, stdout, stderr, seconds)."""
    body = dict(payload, hook_event_name=event, cwd=str(payload.get("cwd", cwd)))
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, HOOK, event],
        input=json.dumps(body).encode(),
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.decode(), proc.stderr.decode(), time.perf_counter() - t0


def _bash(cmd: str, session: str = "sess-latency") -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": session}


def _named_agent(session: str = "sess-latency") -> dict:
    """The one call that asks the API: a named dispatch gets the task-wall check."""
    return {"tool_name": "Agent", "session_id": session,
            "tool_input": {"prompt": "hook latency diag", "description": "d", "model": "opus", "name": "w1"}}


def _state_path(home) -> str:
    return os.path.join(str(home), ".aiteam", "supervisor-state.json")


# ---------------------------------------------------------------------------
# A. resolve cache
# ---------------------------------------------------------------------------


class TestResolveCache:
    def test_same_cwd_twenty_calls_resolve_at_most_twice(self, tmp_path):
        home, proj = tmp_path / "home", tmp_path / "proj-a"
        home.mkdir()
        proj.mkdir()
        with _FakeApi() as api:
            env = _env(home, api.url)
            for _ in range(20):
                rc, _out, _err, _t = _run_hook("PreToolUse", _named_agent(), proj, env)
                assert rc == 0
            n = len(api.resolves(proj))
        assert n <= 2, f"20 calls in one cwd made {n} resolve requests (want <= 0.1 per call)"

    @pytest.mark.parametrize("payload", [
        pytest.param(_bash("ls"), id="bash"),
        pytest.param({"tool_name": "Edit", "session_id": "s",
                      "tool_input": {"file_path": "a.py", "new_string": "x = 1"}}, id="edit"),
        pytest.param({"tool_name": "Workflow", "session_id": "s",
                      "tool_input": {"script": "await agent('x', { model: 'opus' })"}}, id="workflow"),
        pytest.param({"tool_name": "Agent", "session_id": "s",
                      "tool_input": {"prompt": "x", "model": "opus"}}, id="unnamed-agent"),
        # No model is not blocked any more, and asks nothing of the API either.
        pytest.param({"tool_name": "Workflow", "session_id": "s",
                      "tool_input": {"script": "await agent('x', {label: 'a'})"}}, id="workflow-no-model"),
        pytest.param({"tool_name": "Agent", "session_id": "s",
                      "tool_input": {"prompt": "x", "subagent_type": "general-purpose"}}, id="agent-no-model"),
    ])
    def test_calls_without_the_task_wall_check_make_no_request(self, tmp_path, payload):
        home = tmp_path / "home"
        home.mkdir()
        with _FakeApi() as api:
            rc, _out, err, _t = _run_hook("PreToolUse", payload, tmp_path, _env(home, api.url))
            assert rc == 0, err
            assert api.log == []

    def test_another_cwd_does_not_reuse_the_cache(self, tmp_path):
        home, proj_a, proj_b = tmp_path / "home", tmp_path / "proj-a", tmp_path / "proj-b"
        for d in (home, proj_a, proj_b):
            d.mkdir()
        with _FakeApi(projects={os.path.realpath(proj_b): "proj-B"}) as api:
            env = _env(home, api.url)
            for _ in range(3):
                _run_hook("PreToolUse", _named_agent(), proj_a, env)
            _run_hook("PreToolUse", _named_agent(), proj_b, env)
            assert len(api.resolves(proj_a)) == 1
            assert len(api.resolves(proj_b)) == 1, "a second project must resolve on its own"
        cache = json.load(open(_state_path(home)))["project_id_by_cwd"]
        assert cache[os.path.realpath(proj_a)]["id"] == "proj-A"
        assert cache[os.path.realpath(proj_b)]["id"] == "proj-B"

    def test_no_project_answer_is_cached_too(self, tmp_path):
        home, loose = tmp_path / "home", tmp_path / "not-a-project"
        home.mkdir()
        loose.mkdir()
        with _FakeApi(projects={os.path.realpath(loose): ""}) as api:
            env = _env(home, api.url)
            for _ in range(10):
                _run_hook("PreToolUse", _named_agent(), loose, env)
            assert len(api.resolves(loose)) == 1

    def test_expired_entry_is_refreshed(self, tmp_path):
        home, proj = tmp_path / "home", tmp_path / "proj-a"
        home.mkdir()
        proj.mkdir()
        os.makedirs(os.path.dirname(_state_path(home)))
        with open(_state_path(home), "w") as f:
            json.dump({"project_id_by_cwd": {os.path.realpath(proj): {"id": "old", "at": 0}}}, f)
        with _FakeApi() as api:
            _run_hook("PreToolUse", _named_agent(), proj, _env(home, api.url))
            assert len(api.resolves(proj)) == 1
        entry = json.load(open(_state_path(home)))["project_id_by_cwd"][os.path.realpath(proj)]
        assert entry["id"] == "proj-A" and entry["at"] > 0

    def test_failed_resolve_caches_nothing_and_keeps_the_stale_id(self):
        key = os.path.realpath(os.getcwd())
        state = {"project_id_by_cwd": {key: {"id": "stale", "at": 0}}}
        with mock.patch.object(wr, "_open_api", side_effect=OSError("down")):
            assert wr._resolve_project_id(state, os.getcwd()) == "stale"
        assert state["project_id_by_cwd"][key]["at"] == 0

    def test_an_answer_from_this_call_is_not_asked_for_twice(self):
        state: dict = {}
        http: dict = {}
        resp = mock.MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = mock.MagicMock(return_value=False)
        resp.read.return_value = json.dumps({"project_id": ""}).encode()
        with mock.patch.object(wr, "_open_api", return_value=resp) as opened:
            assert wr._resolve_project_id(state, os.getcwd(), http=http) is None
            state.clear()  # even with the cache gone, this call already has its answer
            assert wr._resolve_project_id(state, os.getcwd(), http=http) is None
        assert opened.call_count == 1
        with mock.patch.object(wr, "_open_api", side_effect=OSError("down")) as opened:
            http = {}
            assert wr._resolve_project_id({}, os.getcwd(), http=http) is None
            assert wr._resolve_project_id({}, os.getcwd(), http=http) is None
        assert opened.call_count == 1, "a request that just failed must not be retried in the same call"


# ---------------------------------------------------------------------------
# B. local guards before any HTTP
# ---------------------------------------------------------------------------


_STALLED_BLOCKS = [
    pytest.param(
        {"tool_name": "Bash", "tool_input": {"command": "git add .env"}},
        "敏感文件",
        id="bash-git-add-env",
    ),
]


class TestGuardsBeforeHttp:
    @pytest.mark.parametrize("payload, needle", _STALLED_BLOCKS)
    def test_block_lands_fast_while_the_api_stalls(self, tmp_path, payload, needle):
        home = tmp_path / "home"
        home.mkdir()
        with _FakeApi(delay=3.0) as api:
            try:
                rc, _out, err, took = _run_hook(
                    "PreToolUse", dict(payload, session_id="s6"), tmp_path, _env(home, api.url),
                    timeout=5.0,  # Claude Code's own limit for this hook
                )
            except subprocess.TimeoutExpired:
                pytest.fail("hook still running at 5s: Claude Code would kill it and run the tool")
        assert rc == 2 and needle in err
        assert took < 0.5, f"block took {took:.2f}s with the API stalled"

    def test_team_in_another_project_is_not_blocked(self, tmp_path):
        """team_name is ignored by Claude Code, so a cross-project check on it guarded nothing."""
        home = tmp_path / "home"
        home.mkdir()
        with _FakeApi(projects={os.path.realpath(tmp_path): "proj-OTHER"}) as api:
            payload = {"tool_name": "Agent", "session_id": "xp",
                       "tool_input": {"prompt": "work", "model": "opus", "team_name": "team-a"}}
            rc, _out, err, _t = _run_hook("PreToolUse", payload, tmp_path, _env(home, api.url))
        assert rc == 0, err
        assert "跨项目" not in err

    def test_fresh_no_project_answer_is_asked_once_per_call(self, tmp_path):
        """An unregistered directory: one resolve per call, no advisory that needs the project."""
        home, loose = tmp_path / "home", tmp_path / "loose"
        home.mkdir()
        loose.mkdir()
        with _FakeApi(projects={os.path.realpath(loose): ""}) as api:
            payload = {"tool_name": "Agent", "session_id": "xp",
                       "tool_input": {"prompt": "work", "model": "opus", "team_name": "team-a"}}
            rc, _out, err, _t = _run_hook("PreToolUse", payload, loose, _env(home, api.url))
            n = len(api.resolves(loose))
        assert rc == 0, err
        assert n == 1


# ---------------------------------------------------------------------------
# Agent chain: each resource at most once per invocation
# ---------------------------------------------------------------------------


class TestAgentChainFetchesOnce:
    _PAYLOAD = {
        "tool_name": "Agent",
        "session_id": "chain",
        "tool_input": {"description": "d", "prompt": "hook latency diag", "model": "opus",
                       "subagent_type": "general-purpose", "name": "w1", "team_name": "team-a"},
    }

    def test_each_resource_fetched_at_most_once(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        # No running team task: the check falls back to running-count, which
        # says 1, so the task-wall match runs as well.
        with _FakeApi(team_tasks=[]) as api:
            rc, _out, _err, _t = _run_hook("PreToolUse", self._PAYLOAD, tmp_path, _env(home, api.url))
            gets = [(r["path"], r["project"]) for r in api.log if r["method"] == "GET"]
        assert rc == 0
        counts = {key: gets.count(key) for key in set(gets)}
        assert counts == {
            ("/api/teams", "proj-A"): 1,
            ("/api/teams/t1/tasks", "proj-A"): 1,
            ("/api/projects/proj-A/tasks/running-count", "proj-A"): 1,
            ("/api/projects/proj-A/task-wall", "proj-A"): 1,
        }

    def test_post_tool_use_asks_nothing_and_says_nothing(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        with _FakeApi(team_tasks=[]) as api:
            rc, out, err, _t = _run_hook("PostToolUse", self._PAYLOAD, tmp_path, _env(home, api.url))
            assert api.log == []
        assert (rc, out, err) == (0, "", "")
        assert not os.path.exists(_state_path(home))

    def test_memo_also_holds_a_failure(self):
        http: dict = {}
        with mock.patch.object(wr, "_open_api", side_effect=OSError("stall")) as opened:
            for _ in range(3):
                with pytest.raises(OSError):
                    wr._get_data_list("http://x", "/api/teams", "p", http)
        assert opened.call_count == 1


# ---------------------------------------------------------------------------
# C. S4 process deadline
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _repo_with_clean_worktrees(tmp_path, n: int):
    repo = tmp_path / "main"
    repo.mkdir()
    _git(["init", "-b", "master"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "README.md").write_text("hello\n")
    _git(["add", "README.md"], repo)
    _git(["commit", "-m", "initial"], repo)
    wts = []
    for i in range(n):
        wt = repo / ".claude" / "worktrees" / f"wt{i}"
        _git(["worktree", "add", str(wt), "-b", f"worktree-wt{i}"], repo)
        wts.append(wt)
    return repo, wts


def _slow_git_shim(tmp_path, seconds: float) -> str:
    real = shutil.which("git")
    shim = tmp_path / "shim"
    shim.mkdir()
    script = shim / "git"
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        sleep {seconds}
        exec "{real}" "$@"
    """))
    script.chmod(0o755)
    return str(shim)


_SINGLE_TARGET_HINT = "只拆一个目标仍然超时"


class TestS4Deadline:
    # One worktree is assessed with two blocking probes (task 8fd94cd7), which a
    # 1s-per-call git fits into the budget; 2s per call does not.
    @pytest.mark.parametrize(("n", "seconds"), [(1, 2), (3, 1)], ids=["one-worktree", "three-worktrees"])
    def test_slow_git_blocks_inside_the_hook_limit_with_a_timeout_message(self, tmp_path, n, seconds,
                                                                          production_limits):
        repo, wts = _repo_with_clean_worktrees(tmp_path, n)
        shim = _slow_git_shim(tmp_path, seconds)
        home = tmp_path / "home"
        home.mkdir()
        cmd = "; ".join(f'git worktree remove "{wt}"' for wt in wts)
        try:
            rc, _out, err, took = _run_hook(
                "PreToolUse", _bash(cmd), repo, _env(home, "http://127.0.0.1:9", shim), timeout=6.0
            )
        except subprocess.TimeoutExpired:
            pytest.fail("S4 still probing at 6s: Claude Code kills it at 5s and the teardown runs unassessed")
        assert rc == 2
        assert "超时" in err and "已按拦截处理" in err and "不要重放" in err
        if n == 1:
            # Splitting cannot help a single slow target: the way out is a manual check.
            assert _SINGLE_TARGET_HINT in err and "请分批" not in err, err
        else:
            assert "请分批" in err and _SINGLE_TARGET_HINT not in err, err
        assert took <= 4.2, f"hook took {took:.2f}s"

    def test_fast_git_still_gets_a_full_assessment(self, tmp_path):
        """The deadline must not turn ordinary teardowns into timeouts."""
        repo, wts = _repo_with_clean_worktrees(tmp_path, 3)
        home = tmp_path / "home"
        home.mkdir()
        cmd = "; ".join(f'git worktree remove "{wt}"' for wt in wts)
        rc, out, err, _t = _run_hook("PreToolUse", _bash(cmd), repo, _env(home, "http://127.0.0.1:9"))
        assert rc == 0, err
        assert "超时" not in out + err

    @staticmethod
    def _deadline_passes_in_the_assessment(monkeypatch):
        """The budget runs out once the line is read, while the targets are being probed."""
        monkeypatch.setattr(wr, "_hook_deadline", time.monotonic() + 60)
        monkeypatch.setattr(wr._sibling("teardown_guard.py").Assessment, "_remaining", lambda self: -1.0)

    def test_expired_deadline_blocks_teardown_in_process(self, tmp_path, monkeypatch, capsys):
        repo, wts = _repo_with_clean_worktrees(tmp_path, 1)
        self._deadline_passes_in_the_assessment(monkeypatch)
        event = {"tool_name": "Bash", "cwd": str(repo), "hook_event_name": "PreToolUse",
                 "tool_input": {"command": f'git worktree remove "{wts[0]}"'}}
        with pytest.raises(SystemExit) as exc:
            wr._check_local_guards(event)
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "超时" in err and _SINGLE_TARGET_HINT in err and "请分批" not in err
        assert "判为拆除的依据：git worktree remove。" in err, err

    def test_a_deadline_gone_before_the_line_is_read_still_blocks(self, tmp_path, monkeypatch, capsys):
        """Out of budget before the first disk read: the timeout block says it stopped reading the line."""
        repo, wts = _repo_with_clean_worktrees(tmp_path, 1)
        monkeypatch.setattr(wr, "_hook_deadline", time.monotonic() - 1)
        event = {"tool_name": "Bash", "cwd": str(repo), "hook_event_name": "PreToolUse",
                 "tool_input": {"command": f'git worktree remove "{wts[0]}"'}}
        with pytest.raises(SystemExit) as exc:
            wr._check_local_guards(event)
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "超时" in err and "卡在" in err

    @pytest.mark.parametrize(
        "cmd, single",
        [
            ("git branch -D worktree-wt0", True),
            ("git branch -D worktree-wt0 worktree-wt1", False),
            ('git worktree remove "{wt}"; git branch -D worktree-wt1', False),
        ],
        ids=["one-ref", "two-refs", "worktree-plus-ref"],
    )
    def test_deadline_message_counts_every_teardown_target(
        self, tmp_path, monkeypatch, capsys, cmd, single
    ):
        repo, wts = _repo_with_clean_worktrees(tmp_path, 2)
        self._deadline_passes_in_the_assessment(monkeypatch)
        event = {"tool_name": "Bash", "cwd": str(repo), "hook_event_name": "PreToolUse",
                 "tool_input": {"command": cmd.format(wt=wts[0])}}
        with pytest.raises(SystemExit) as exc:
            wr._check_local_guards(event)
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert (_SINGLE_TARGET_HINT in err) is single, err
        assert ("请分批" in err) is not single, err

    def test_git_probe_is_capped_by_the_deadline(self, tmp_path, monkeypatch):
        shim = _slow_git_shim(tmp_path, 3)
        monkeypatch.setenv("PATH", shim + os.pathsep + os.environ.get("PATH", ""))
        monkeypatch.setattr(wr, "_hook_deadline", time.monotonic() + 0.3)
        t0 = time.perf_counter()
        code, _ = wr._run_git_readonly(["status"], cwd=str(tmp_path))
        took = time.perf_counter() - t0
        assert code == wr._GIT_UNAVAILABLE
        assert took < 1.0, f"probe ran {took:.2f}s past a 0.3s deadline (grandchild kept the pipe?)"

    def test_s5_under_an_expired_deadline_still_only_warns(self, tmp_path, monkeypatch):
        """Out of time, S5 warns and never blocks (maintainer ruling D4, task 3adfedf9)."""
        monkeypatch.setattr(wr, "_hook_deadline", time.monotonic() - 1)
        event = {"tool_name": "Bash", "cwd": str(tmp_path), "hook_event_name": "PreToolUse",
                 "session_id": "a1", "tool_input": {"command": "git commit -m x"}}
        warnings = wr._check_local_guards(event)
        assert any("检查未能完成，未拦截" in w for w in warnings)


# The real hook script, with one kind of call made to hang for 10 s first (a listing
# on a hung mount, a read on a stalled disk, an import from it): far past the 5 s
# Claude Code allows. `open` covers pathlib's reads too; `open_code` is how modules load.
# The import of the notice module is stalled by its file name; runpy has read the hook itself already.
# The watchdog's way out (os._exit) first notes, in `trace`, the tool call it read and the guards it judged due.
_STUCK_HOOK = textwrap.dedent("""\
    import _io, builtins, io, json, os, runpy, sys, time
    def judged(code, write=io.open, leave=os._exit):
        dog = vars(sys.modules["__main__"]).get("_WATCHDOG")
        with write({trace!r}, "w", encoding="utf-8") as f:
            json.dump({{"read": bool(dog and dog.raw), "due": dog and dog.due}}, f)
        leave(code)
    os._exit = judged
    def stuck(real, ending):
        def call(path=".", *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and ending in os.fspath(path):
                time.sleep(10)
            return real(path, *args, **kwargs)
        return call
    os.listdir = stuck(os.listdir, {listdir!r})
    builtins.open = io.open = stuck(io.open, {open!r})
    io.open_code = _io.open_code = stuck(io.open_code, {open_code!r})  # the import system calls _io's
    sys.argv = [{hook!r}, "PreToolUse"]
    runpy.run_path({hook!r}, run_name="__main__")
""")


class TestWatchdog:
    """One step stuck past the deadline still gets the guard's answer before Claude Code's limit.

    The deadline is looked at between steps, so it cannot cut a system call that
    blocks; the script entry's watchdog answers for the guard at work instead
    (design §4.0). The budget is shortened through the test seam, so the answer
    is due about a second after start rather than 3.75 s.
    """

    @staticmethod
    def _run_stuck(tmp_path, payload: dict, cwd, listdir: str = "\0", open_: str = "\0", open_code: str = "\0",
                   **extra_env: str):
        script = tmp_path / "stuck_hook.py"
        script.write_text(_STUCK_HOOK.format(listdir=listdir, open=open_, open_code=open_code, hook=HOOK,
                                             trace=str(tmp_path / "judged.json")))
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        env = dict(_env(home, "http://127.0.0.1:9"), **{wr._BUDGET_ENV: "1.0"}, **extra_env)
        body = dict(payload, hook_event_name="PreToolUse", cwd=str(cwd))
        t0 = time.perf_counter()
        try:
            proc = subprocess.run([sys.executable, str(script)], input=json.dumps(body).encode(),
                                  capture_output=True, cwd=str(cwd), env=env, timeout=8)
        except subprocess.TimeoutExpired:
            pytest.fail("the hook waited out the stuck call: Claude Code kills it at 5 s and runs the tool")
        return proc.returncode, proc.stdout.decode(), proc.stderr.decode(), time.perf_counter() - t0

    def test_s4_stuck_listing_a_directory_still_blocks_in_time(self, tmp_path):
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        (repo / ".worktrees").mkdir()
        rc, out, err, took = self._run_stuck(tmp_path, _bash(f"rm -rf {repo}/.worktrees"), repo,
                                             listdir=".worktrees")
        assert rc == 2, (out, err)
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"  # one document
        assert "超时" in err and f"卡在：列出目录 {repo}/.worktrees" in err, err
        assert "判为拆除的依据：rm 带递归参数（-rf）" in err, err
        assert took < 4.0, f"answered after {took:.2f}s"

    def test_s5_stuck_reading_the_claims_still_only_warns_in_time(self, tmp_path):
        """Out of time S5 warns and never blocks (maintainer ruling D4, task 3adfedf9), watchdog or not."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        rc, out, err, took = self._run_stuck(tmp_path, _bash("git commit -m x"), repo, open_="branch-claims.json")
        assert rc == 0, (out, err)
        context = json.loads(out)["hookSpecificOutput"]
        assert "permissionDecision" not in context, context
        assert "未能完成，未拦截" in context["additionalContext"], context
        assert "卡在：核对分支认领" in context["additionalContext"], context
        assert took < 4.0, f"answered after {took:.2f}s"

    def test_a_teardown_stuck_before_s4_reaches_it_still_blocks_in_time(self, tmp_path):
        """Stuck reading the shared state, ahead of every guard: the line is a teardown, so S4 answers."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        rc, out, err, took = self._run_stuck(tmp_path, _bash("git branch -D topic"), repo,
                                             open_="supervisor-state.json")
        assert rc == 2, (out, err)
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "超时" in err and "卡在：开始评估之前" in err, err
        assert took < 4.0, f"answered after {took:.2f}s"

    def test_a_plugin_copy_stuck_reading_its_settings_still_blocks_in_time(self, tmp_path):
        """The plugin copy reads settings.json to learn whether to yield: the watchdog is armed before."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        claude = tmp_path / "claude"
        claude.mkdir()
        (claude / "settings.json").write_text('{"hooks": {}}')
        rc, out, err, took = self._run_stuck(
            tmp_path, _bash("git branch -D topic"), repo, open_="settings.json",
            CLAUDE_PLUGIN_ROOT=os.path.dirname(os.path.dirname(HOOK)), CLAUDE_CONFIG_DIR=str(claude))
        assert rc == 2, (out, err)
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert took < 4.0, f"answered after {took:.2f}s"

    @pytest.mark.parametrize("stall", [
        pytest.param({"open_": "wake_config.json"}, id="notice-records"),
        pytest.param({"open_code": "user_notice"}, id="notice-module-import"),
    ])
    def test_a_block_stuck_while_it_is_rendered_is_still_written_in_time(self, tmp_path, stall):
        """S4 blocks at once (a runtime operand), then rendering the deny hangs: the watchdog's static one goes out."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        rc, out, err, took = self._run_stuck(tmp_path, _bash('git branch -D "$X"'), repo, **stall)
        assert rc == 2, (out, err)
        doc = json.loads(out)["hookSpecificOutput"]  # one document, whole
        assert doc["permissionDecision"] == "deny" and "超时" in doc["additionalContext"], doc
        assert took < 4.0, f"answered after {took:.2f}s"

    @pytest.mark.parametrize(("cmd", "rc", "says"), [
        pytest.param("git branch -D topic", 2, "超时（卡在：载入守卫代码）", id="teardown-blocks"),
        pytest.param("git branch -D topic", 2, "判为拆除的依据：git branch 带删除参数（-D）", id="teardown-says-why"),
        pytest.param("git worktree remove>/tmp/log .worktrees/dirty", 2, "判为拆除的依据：git worktree remove",
                     id="redirection-glued-to-the-action"),
        pytest.param("git -c alias.x='branch -D' x topic", 2, "判为拆除的依据：git 子命令 x 是本行用 -c 定义的别名",
                     id="git-alias-defined-on-the-line"),
        pytest.param("cd /tmp && rm -rf build", 2, "判为拆除的依据：rm 带递归参数（-rf）", id="recursive-rm-blocks"),
        pytest.param("git commit -m x", 0, "评估超时（卡在：载入守卫代码）", id="commit-warns"),
        pytest.param("ls -la", 0, "", id="other-says-nothing"),
        pytest.param(BACKGROUND_E2E_LINE, 0, "", id="e2e-run-in-a-worktree-says-nothing"),
        pytest.param(PATCH_AND_TEST_LINE, 0, "", id="patch-test-restore-in-a-worktree-says-nothing"),
        pytest.param("grep -R -n -- rm src", 0, "", id="rm-as-a-grep-pattern-says-nothing"),
        pytest.param("cat <<'EOF'\nrm -rf build\nEOF", 0, "", id="quoted-heredoc-cat-prints-says-nothing"),
        pytest.param('IFS= read -r confirm; "$PYTHON" -V', 0, "", id="prefix-ifs-says-nothing"),
        pytest.param('A=-D; git branch "$A" topic', 2, "依据：git branch 后面的动作或选项要到运行时才确定（$A）",
                     id="branch-option-from-a-variable"),
        pytest.param('rm -- "$tmp"', 0, "", id="runtime-operand-past-double-dash-says-nothing"),
        pytest.param("alias | grep branch", 0, "", id="aliases-listed-says-nothing"),
    ])
    def test_an_import_stuck_after_the_call_is_read_still_answers_in_time(self, tmp_path, cmd, rc, says):
        """The tool call is read, then an import below the watchdog hangs: the watchdog asks which guards the line
        is for the way the main flow would have (shell_lexer, loaded before it is armed), and S4 says what made
        the line a teardown (design §4.0). Commands on the line, not words: two lines the session records hold,
        one running inside a worktree, one removing a single file, were blocked on a saturated machine when the
        watchdog read words alone (task a13520b9). Silent means judged and found no guard's: the trace shows the
        line was read and judged before the watchdog let it through."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        got, out, err, took = self._run_stuck(tmp_path, _bash(cmd), repo, open_code="urllib")
        assert got == rc, (out, err)
        if says:
            assert says in json.loads(out)["hookSpecificOutput"]["additionalContext"], out
        else:
            assert out == "", out
        judged = json.loads((tmp_path / "judged.json").read_text(encoding="utf-8"))
        assert judged["read"] and judged["due"] is not None, judged
        assert ("S4" in judged["due"]) is (rc == 2), judged
        assert took < 4.0, f"answered after {took:.2f}s"

    def test_a_commit_whose_message_names_a_teardown_word_only_warns_when_stuck(self, tmp_path):
        """The words of `-m` are no commands: stuck before the guards, the line is S5's, which never blocks."""
        repo, _wts = _repo_with_clean_worktrees(tmp_path, 0)
        rc, out, err, took = self._run_stuck(tmp_path, _bash('git commit -m "rm the branch, drop the worktree"'),
                                             repo, open_="supervisor-state.json")
        assert rc == 0, (out, err)
        context = json.loads(out)["hookSpecificOutput"]
        assert "permissionDecision" not in context and "未能完成，未拦截" in context["additionalContext"], context
        assert took < 4.0, f"answered after {took:.2f}s"

    @pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="the process start is read on macOS and Linux")
    def test_the_deadline_counts_from_the_process_start(self, tmp_path):
        """The host's 5 s run from spawn; a start-up the machine's load stretches is part of them."""
        probe = textwrap.dedent(f"""\
            import sys, time
            time.sleep(0.5)  # a slow start-up, before the hook file is even read
            sys.path.insert(0, {_src_dir()!r})
            import aiteam.hooks.workflow_reminder as wr
            print(time.monotonic() - wr._HOOK_T0)
        """)
        age = float(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                                   check=True, timeout=30).stdout)
        assert 0.5 <= age < 5.0, age

    def test_it_stands_down_once_the_guards_have_answered(self, tmp_path):
        """The reminders after the guards may take longer than the budget: the watchdog leaves them be."""
        home = tmp_path / "home"
        home.mkdir()
        with _FakeApi(delay=0.4, team_tasks=[]) as api:
            env = dict(_env(home, api.url), **{wr._BUDGET_ENV: "0.1"})
            rc, out, err, took = _run_hook("PreToolUse", TestAgentChainFetchesOnce._PAYLOAD, tmp_path, env)
            asked = [r["path"] for r in api.log]
        assert rc == 0, err
        assert "permissionDecision" not in out
        assert asked[-1] == "/api/projects/proj-A/task-wall", f"cut short after {took:.2f}s: {asked}"


class TestDeadlineLifecycle:
    """main() called in-process: the deadline must be this call's, and must not outlive it."""

    @staticmethod
    def _call_main(monkeypatch, tmp_path, payload: dict):
        monkeypatch.setattr(wr, "_hook_deadline", None)  # restored at teardown whatever main() leaves
        os.makedirs(str(tmp_path / "data"), exist_ok=True)
        monkeypatch.setattr(wr, "_supervisor_state_file", lambda: str(tmp_path / "data" / "supervisor-state.json"))
        monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9")  # refused at once, never the real API
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        out, err = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO())
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        code = 0
        try:
            wr.main()
        except SystemExit as exc:
            code = exc.code
        err.seek(0)
        return code, err.read()

    def test_in_process_main_counts_its_deadline_from_its_own_start(self, tmp_path, monkeypatch):
        repo, wts = _repo_with_clean_worktrees(tmp_path, 1)
        monkeypatch.setattr(wr, "_HOOK_T0", time.monotonic() - 60)  # module imported a minute ago
        payload = {"tool_name": "Bash", "session_id": "inproc", "cwd": str(repo),
                   "hook_event_name": "PreToolUse",
                   "tool_input": {"command": f'git worktree remove "{wts[0]}"'}}
        code, err = self._call_main(monkeypatch, tmp_path, payload)
        assert code == 0, f"a clean teardown was blocked: {err}"

    @pytest.mark.parametrize(
        "command", ["ls", "git add .env"], ids=["returns", "exits-2"]
    )
    def test_main_leaves_no_deadline_behind(self, tmp_path, monkeypatch, command):
        payload = {"tool_name": "Bash", "session_id": "inproc", "cwd": str(tmp_path),
                   "hook_event_name": "PreToolUse", "tool_input": {"command": command}}
        self._call_main(monkeypatch, tmp_path, payload)
        assert wr._hook_deadline is None
        code, out = wr._run_git_readonly(["--version"], cwd=str(tmp_path))
        assert code == 0 and out.startswith("git version")


# ---------------------------------------------------------------------------
# D. shared state under concurrency
# ---------------------------------------------------------------------------


_WRITER = textwrap.dedent("""\
    import json, sys, time
    sys.path.insert(0, {src!r})
    import aiteam.hooks.{mod} as m
    big = {{"k%d" % i: "v" * 200 for i in range(1500)}}
    stop = time.time() + {secs}
    while time.time() < stop:
        {call}
""")

_READER = textwrap.dedent("""\
    import json, sys, time
    path, secs = sys.argv[1], float(sys.argv[2])
    bad = reads = 0
    stop = time.time() + secs
    while time.time() < stop:
        try:
            raw = open(path, encoding="utf-8").read()
        except FileNotFoundError:
            continue
        reads += 1
        try:
            json.loads(raw)
        except ValueError:
            bad += 1
    print(json.dumps({"reads": reads, "bad": bad}))
""")


def _src_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(wr.__file__)))


class TestSharedStateConcurrency:
    def test_concurrent_saves_never_expose_a_torn_file(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        path = _state_path(home)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            json.dump({}, f)
        env = _env(home, "http://127.0.0.1:9")
        secs = 1.5
        calls = {
            "workflow_reminder": 'm._save_supervisor_state({"big": big, "n": time.time()})',
        }
        writers = [
            subprocess.Popen(
                [sys.executable, "-c", _WRITER.format(src=_src_dir(), mod=mod, secs=secs, call=call)],
                env=env,
            )
            for mod, call in calls.items()
            for _ in range(6)
        ]
        reader = subprocess.run(
            [sys.executable, "-c", _READER, path, str(secs)], capture_output=True, text=True, env=env
        )
        for w in writers:
            w.wait(timeout=30)
        result = json.loads(reader.stdout)
        assert result["reads"] > 50
        assert result["bad"] == 0, f"{result['bad']} of {result['reads']} reads saw a half-written file"
        json.load(open(path))

    def test_concurrent_hooks_keep_every_bucket(self, tmp_path):
        home, proj = tmp_path / "home", tmp_path / "proj"
        home.mkdir()
        proj.mkdir()
        path = _state_path(home)
        os.makedirs(os.path.dirname(path))
        now = time.time()
        seed = {
            "session_scoped": {f"s{i}": {"_ts": now, "workflow_reminder_shown": True} for i in range(300)},
        }
        with open(path, "w") as f:
            json.dump(seed, f)
        workers, per_worker = 12, 10
        workflow = {"tool_name": "Workflow", "tool_input": {"script": "await agent('x', { model: 'opus' })"}}
        shown: dict[int, int] = {}
        with _FakeApi() as api:
            env = _env(home, api.url)

            def work(i: int) -> None:
                for _ in range(per_worker):
                    rc, out, _err, _t = _run_hook("PreToolUse", dict(workflow, session_id=f"w{i}"), proj, env)
                    assert rc == 0
                    if out and "Workflow 运行已自动追踪" in json.loads(out)["hookSpecificOutput"]["additionalContext"]:
                        shown[i] = shown.get(i, 0) + 1

            threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        final = json.load(open(path))
        assert len([k for k in final["session_scoped"] if k.startswith("s")]) == 300
        # Every session saw its reminder, and (no lock file, so exactness is not
        # promised) nearly always exactly once: a lost save only means one more.
        assert set(shown) == set(range(workers)), shown
        assert sum(shown.values()) <= workers + 2, shown
        assert len([k for k in final["session_scoped"] if k.startswith("w")]) == workers
        leftovers = sorted(set(os.listdir(os.path.dirname(path))) - {"supervisor-state.json"})
        assert leftovers == [], f"lock or temp files left in the data directory: {leftovers}"


class _JsonSpy:
    """Stands in for a hook module's `json`; runs `on_dump` before each json.dump."""

    def __init__(self, on_dump):
        self._on_dump = on_dump
        self.dumps_seen = 0

    def __getattr__(self, name):
        return getattr(json, name)

    def dump(self, obj, fp, **kw):
        self.dumps_seen += 1
        self._on_dump(self.dumps_seen)
        return json.dump(obj, fp, **kw)


def _land_other_save(path: str, content: dict) -> None:
    """Another process's save, the way every current writer lands one: a new file renamed in."""
    tmp = f"{path}.other.{time.monotonic_ns()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(content, f)
    os.replace(tmp, path)


class TestSaveRace:
    """A save that lands between this save's re-read and its replace (no lock file to stop it)."""

    def _wr_setup(self, tmp_path, monkeypatch):
        path = str(tmp_path / "supervisor-state.json")
        monkeypatch.setattr(wr, "_supervisor_state_file", lambda: path)
        os.makedirs(str(tmp_path), exist_ok=True)
        monkeypatch.setattr(wr, "_SAVE_BACKOFF_S", 0.0, raising=False)
        with open(path, "w") as f:
            json.dump({"session_scoped": {"a": {"_ts": 1.0}}}, f)
        state = wr._load_supervisor_state()
        base = json.loads(json.dumps(state))
        state["session_scoped"]["mine"] = {"_ts": 2.0, "workflow_reminder_shown": True}
        return path, state, base

    def test_workflow_reminder_merges_again_instead_of_overwriting(self, tmp_path, monkeypatch):
        path, state, base = self._wr_setup(tmp_path, monkeypatch)
        other = {"session_scoped": {"a": {"_ts": 1.0}, "b": {"_ts": 3.0}},
                 "project_id_by_cwd": {"/r": {"id": "p", "at": 1.0}}}

        def on_dump(n):
            if n == 1:
                _land_other_save(path, other)

        monkeypatch.setattr(wr, "json", _JsonSpy(on_dump))
        wr._save_supervisor_state(state, base)
        final = json.load(open(path))
        assert set(final["session_scoped"]) == {"a", "b", "mine"}, "the other save's bucket was overwritten"
        assert "project_id_by_cwd" in final

    def test_workflow_reminder_gives_up_rather_than_clobber_a_busy_file(self, tmp_path, monkeypatch):
        path, state, base = self._wr_setup(tmp_path, monkeypatch)

        def on_dump(n):
            _land_other_save(path, {"session_scoped": {"a": {"_ts": 100.0 + n}}})

        spy = _JsonSpy(on_dump)
        monkeypatch.setattr(wr, "json", spy)
        wr._save_supervisor_state(state, base)
        final = json.load(open(path))
        assert final == {"session_scoped": {"a": {"_ts": 100.0 + spy.dumps_seen}}}, "a winner's save was overwritten"
        assert spy.dumps_seen == wr._SAVE_ATTEMPTS

    def test_saves_leave_no_lock_or_temp_file(self, tmp_path, monkeypatch):
        """Runtime lock files are ruled out for this state (see the comment above _SAVE_ATTEMPTS)."""
        path, state, base = self._wr_setup(tmp_path, monkeypatch)
        wr._save_supervisor_state(state, base)
        assert sorted(os.listdir(tmp_path)) == ["supervisor-state.json"]


class TestMergeState:
    def test_a_value_this_call_changed_wins_as_written(self):
        """No counters live in this state any more, so an int is a plain value."""
        assert wr._merge_state({"c": 5}, {"c": 6}, {"c": 9}) == {"c": 6}

    def test_untouched_keys_keep_theirs(self):
        merged = wr._merge_state({"a": 1, "t": 1.0}, {"a": 1, "t": 1.0}, {"a": 3, "t": 2.0, "x": 1})
        assert merged == {"a": 3, "t": 2.0, "x": 1}

    def test_nested_entries_from_both_sides_survive(self):
        base = {"session_scoped": {"a1": {"_ts": 1.0}}}
        mine = {"session_scoped": {"a1": {"_ts": 1.0}, "a2": {"_ts": 2.0}}}
        theirs = {"session_scoped": {"a1": {"_ts": 1.0}, "a3": {"_ts": 3.0}}}
        merged = wr._merge_state(base, mine, theirs)
        assert set(merged["session_scoped"]) == {"a1", "a2", "a3"}

    def test_delete_applies_only_if_nobody_else_changed_the_value(self):
        assert wr._merge_state({"k": 1}, {}, {"k": 1}) == {}
        assert wr._merge_state({"k": 1}, {}, {"k": 2}) == {"k": 2}

    def test_save_merges_onto_what_is_on_disk_now(self, tmp_path, monkeypatch):
        path = str(tmp_path / "supervisor-state.json")
        monkeypatch.setattr(wr, "_supervisor_state_file", lambda: path)
        os.makedirs(str(tmp_path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"project_id_by_cwd": {"/r1": {"id": "p1", "at": 1}}}, f)
        state = wr._load_supervisor_state()
        base = json.loads(json.dumps(state))
        state["session_scoped"] = {"mine": {"_ts": 5.0}}
        # another session writes while this call is still busy
        with open(path, "w") as f:
            json.dump({"session_scoped": {"theirs": {"_ts": 7.0}},
                       "project_id_by_cwd": {"/r1": {"id": "p1", "at": 1}, "/r2": {"id": "p2", "at": 2}}}, f)
        wr._save_supervisor_state(state, base)
        final = json.load(open(path))
        assert set(final["session_scoped"]) == {"mine", "theirs"}
        assert set(final["project_id_by_cwd"]) == {"/r1", "/r2"}

    def test_unreadable_file_is_replaced_by_the_whole_state(self, tmp_path, monkeypatch):
        path = str(tmp_path / "supervisor-state.json")
        monkeypatch.setattr(wr, "_supervisor_state_file", lambda: path)
        os.makedirs(str(tmp_path), exist_ok=True)
        with open(path, "w") as f:
            f.write('{"half": ')
        wr._save_supervisor_state({"a": 1}, {})
        assert json.load(open(path)) == {"a": 1}
