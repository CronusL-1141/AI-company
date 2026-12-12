"""A hook process never tears the interpreter down while one of its threads is still alive.

On CPython 3.12 a daemon thread that takes the GIL back while Py_FinalizeEx is
deleting thread states reads its own freed state: the process dies of SIGSEGV
after the hook has answered, and macOS shows "Python quit unexpectedly". The
report that started this (12-12) is workflow_reminder on a PreToolUse Bash call:
its watchdog, set free as the guards answer, about 60 µs before the end. The
crash needs that thread to stall inside a window a few instructions wide, so it
shows only now and then (tests/manual/tools_hook_exit_race.py measures the rate);
its precondition shows on every run, and that is what these tests pin. A probe
registered with atexit lists the threads alive when the teardown starts: the
list must be empty (the watchdog is stood down and joined at exit), or the
teardown must not happen at all (a hook whose fetch may outlive its answer ends
through hook_core.run_and_exit: os._exit once stdout and stderr are flushed).

Real hook files in fresh interpreters, an isolated HOME, and for the workers an
API that answers the one request production sends with 200 and then sends its
body a byte at a time, so a fetch is still running when its hook's deadline has
passed; any other request gets 404.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pydantic import ValidationError
from testlib import serve_in_background

from aiteam.types import PendingRequest

from ._notice_fakes import PLUGIN_HOOKS, REFUSED_URL, ROOT, hook_env

CODEX_HOOKS = ROOT / "plugin" / "harness" / "codex" / "hooks"
TEARDOWN = "[teardown] alive="

# Runs a hook as its host does (as __main__, its folder first on sys.path) and, when the interpreter starts
# its teardown, writes which threads are still alive. The long switch interval keeps the main thread from
# handing the GIL over on a timer, so a thread set free just before the end is still alive here, every run.
_PROBE = f"""\
import atexit, os, runpy, sys, threading

def teardown():
    alive = sorted(t.name for t in threading.enumerate() if t is not threading.main_thread())
    os.write(2, ("\\n{TEARDOWN}" + ",".join(alive) + "\\n").encode())

atexit.register(teardown)
sys.setswitchinterval(60)
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(os.path.abspath(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _run_probed(tmp_path: Path, hook: Path, args: list[str], payload: dict, env: dict):
    """(exit status, stdout, the threads alive when the teardown started or None without a teardown)."""
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    proc = subprocess.run([sys.executable, str(probe), str(hook), *args], input=json.dumps(payload), text=True,
                          encoding="utf-8", capture_output=True, env=env, cwd=tmp_path, timeout=30)
    lines = [line for line in proc.stderr.splitlines() if line.startswith(TEARDOWN)]
    alive = [name for name in lines[-1].removeprefix(TEARDOWN).split(",") if name] if lines else None
    assert "Traceback" not in proc.stderr, proc.stderr
    return proc.returncode, proc.stdout, alive


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    for folder in (".claude", ".codex", ".local/state"):
        (path / folder).mkdir(parents=True)
    return path


def _env(home: Path, api_url: str, **extra: str) -> dict:
    return hook_env(home, api_url, CODEX_HOME=str(home / ".codex"), XDG_STATE_HOME=str(home / ".local/state"),
                    **extra)


# Whether a request is the one the hook under test sends: (method, path, query, JSON body or None).
Accepts = Callable[[str, str, dict, object], bool]


class _DripApi(ThreadingHTTPServer):
    """Answers the accepted request with 200 and a long body a byte at a time: a reply that keeps arriving and
    never ends. Any other request gets 404. ``answered`` holds each accepted request with how many body bytes
    have gone out for it so far."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, accepts: Accepts) -> None:
        super().__init__(("127.0.0.1", 0), _DripHandler)
        self.accepts = accepts
        self.answered: list[dict] = []
        self.refused: list[tuple[str, str]] = []
        self.done = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _DripHandler(BaseHTTPRequestHandler):
    server: _DripApi

    def log_message(self, *args) -> None:
        pass

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        url = urllib.parse.urlsplit(self.path)
        if not self.server.accepts(method, url.path, urllib.parse.parse_qs(url.query), body):
            self.server.refused.append((method, self.path))
            self.send_error(404)
            return
        reply = {"method": method, "path": self.path, "body": body, "sent": 0}
        self.server.answered.append(reply)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            while not self.server.done.wait(0.05):
                self.wfile.write(b" ")
                self.wfile.flush()
                reply["sent"] += 1
        except OSError:
            pass  # the hook's process has ended

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


def _pending_for(host: str, reader: str) -> Accepts:
    """The ledger request of an unread prompt hook: the production body model, then whose prompt it is."""
    def accepts(method: str, path: str, _query: dict, body: object) -> bool:
        if (method, path) != ("POST", "/api/notices/pending"):
            return False
        try:
            request = PendingRequest.model_validate(body)
        except ValidationError:
            return False
        return (request.host, request.reader, request.session_id) == (host, reader, "exit-1")
    return accepts


def _task_lookup(task_id: str) -> Accepts:
    """The sub-agent hook's check of its task binding: GET /api/tasks/{id}, memos left out."""
    def accepts(method: str, path: str, query: dict, _body: object) -> bool:
        return (method, path, query) == ("GET", f"/api/tasks/{task_id}", {"include_memos": ["false"]})
    return accepts


@pytest.fixture()
def dripping_api():
    """A factory: ``dripping_api(accepts)`` starts an API that drips its reply to that request."""
    started: list[tuple[_DripApi, threading.Thread]] = []

    def start(accepts: Accepts) -> _DripApi:
        server = _DripApi(accepts)
        started.append((server, serve_in_background(server)))
        return server

    yield start
    for server, thread in started:
        server.done.set()
        server.shutdown()
        server.server_close()
        thread.join()


# The call in the 12-12 crash report: a read-only Bash line, which no guard judges and no reminder answers.
def _bash_call(cwd: Path) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "exit-1", "cwd": str(cwd),
            "tool_input": {"command": "sed -n 148,162p src/terms.ts; grep -n sameValue -A 3 src/places.ts"}}


class TestWorkflowReminderWatchdog:
    HOOK = PLUGIN_HOOKS / "workflow_reminder.py"

    def test_the_crash_reports_call_joins_the_watchdog_before_the_teardown(self, tmp_path, home):
        status, out, alive = _run_probed(tmp_path, self.HOOK, ["PreToolUse"], _bash_call(home),
                                         _env(home, REFUSED_URL))
        assert (status, out) == (0, "")
        assert alive == [], f"the interpreter tore down with {alive} alive"

    def test_the_plugin_copys_yield_joins_the_watchdog_first(self, tmp_path, home):
        """The sentinel comes first and raises SystemExit, so the interpreter ends this run: the watchdog,
        armed before the sentinel, is stood down and joined before the teardown starts."""
        command = '"/usr/bin/python3" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/workflow_reminder.py"'
        (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": command + " PreToolUse"}]}]}}),
            encoding="utf-8")
        env = _env(home, REFUSED_URL, CLAUDE_PLUGIN_ROOT=str(ROOT / "plugin"), CLAUDE_CONFIG_DIR=str(home / ".claude"))
        status, out, alive = _run_probed(tmp_path, self.HOOK, ["PreToolUse"], _bash_call(home), env)
        assert (status, out) == (0, "")
        assert alive == [], "the yield ends through the interpreter, with the watchdog already gone"

    def test_an_exit_while_the_watchdog_answers_ends_with_its_answer(self, tmp_path):
        """The watchdog has taken the write right when the interpreter exits: the exit-time stand_down waits
        for it, and its own os._exit (in _watch's finally) ends the process with its answer and code."""
        script = tmp_path / "fired.py"
        script.write_text(_WATCHDOG_FIRED, encoding="utf-8")
        proc = subprocess.run([sys.executable, str(script), str(self.HOOK)], text=True, capture_output=True,
                              timeout=20)  # a stand_down that waits for nothing never ends: this fails it
        assert (proc.returncode, proc.stdout) == (2, "answered"), proc.stderr
        assert proc.stderr.startswith("[exit]"), proc.stderr
        assert "[after retire]" not in proc.stderr, "the process went on past the watchdog's answer"


# The watchdog fires at once; its answer waits until the main thread is in its exit handlers, so the one that
# stands the watchdog down (registered by arm) runs while the watchdog holds the write right.
_WATCHDOG_FIRED = """\
import atexit, importlib.util, os, sys, threading, time

spec = importlib.util.spec_from_file_location("workflow_reminder", sys.argv[1])
wr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wr)
atexit.register(lambda: os.write(2, b"[after retire]"))  # atexit is LIFO: this one runs after arm's
exiting = threading.Event()
watchdog = wr._Watchdog()
watchdog._answer = lambda: (exiting.wait(10), time.sleep(0.2), (b"answered", b"", 2))[-1]
watchdog.arm(time.monotonic())
atexit.register(lambda: (os.write(2, b"[exit]"), exiting.set()))  # and this one before it
while not watchdog._fired:
    time.sleep(0.001)
sys.exit(0)
"""


_TASK_ID = "6d1f3c2a-5b7e-4f80-9a41-2c3d4e5f6a7b"
_WORKERS = {
    "cc-unread": (PLUGIN_HOOKS / "channel_unread.py", ["leader-cc"], {}, _pending_for("cc", "leader-cc")),
    "codex-unread": (CODEX_HOOKS / "channel_unread_codex.py", ["leader-codex"], {},
                     _pending_for("codex", "leader-codex")),
    "codex-subagent": (CODEX_HOOKS / "inject_subagent_context_codex.py", [],
                       {"hook_event_name": "SubagentStart", "task_id": _TASK_ID,
                        "project_id": "0a9b8c7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d"}, _task_lookup(_TASK_ID)),
}


@pytest.mark.parametrize("name", list(_WORKERS))
def test_a_fetch_past_its_deadline_is_not_torn_down(tmp_path, home, dripping_api, name):
    """The hook gives up on the fetch at its deadline and answers; the worker thread is still reading."""
    hook, args, extra, accepts = _WORKERS[name]
    api = dripping_api(accepts)
    payload = {"session_id": "exit-1", "cwd": str(home), "prompt": "hi", **extra}
    status, _out, alive = _run_probed(tmp_path, hook, args, payload, _env(home, api.url))
    assert [reply["sent"] >= 2 for reply in api.answered] == [True], (
        f"the fetch under test never got a reply that kept arriving: {api.answered}, refused {api.refused}")
    assert status == 0
    assert not alive, f"the interpreter tore down with {alive} alive"


# ── hook_core.run_and_exit ──────────────────────────────────────────────────

_ENTRY = """\
import atexit, importlib.util, os, sys, threading

spec = importlib.util.spec_from_file_location("hook_core", sys.argv[1])
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)
atexit.register(lambda: os.write(2, b"[teardown]"))
threading.Thread(target=threading.Event().wait, args=(60,), daemon=True).start()


def entry():
{body}


core.run_and_exit(entry)
"""

_BROKEN_STDOUT = """\
    class Broken:
        closed = False
        def write(self, text):
            return len(text)
        def flush(self):
            raise OSError("the reader went away")
    sys.stdout = Broken()"""

# (entry body, exit status, stdout, how stderr ends): the status and output the interpreter itself would give.
_CASES = {
    "returns": ('    print("answer")\n    sys.stderr.write("note")', 0, "answer\n", "note"),
    "exits-2": ('    print("deny")\n    sys.exit(2)', 2, "deny\n", ""),
    "exits-none": ("    sys.exit()", 0, "", ""),
    "exits-text": ('    sys.exit("refused")', 1, "", "refused\n"),
    "raises": ('    raise ValueError("boom")', 1, "", "ValueError: boom\n"),
    "flush-fails": (_BROKEN_STDOUT, 120, "", ""),
}


@pytest.mark.parametrize("case", list(_CASES))
def test_run_and_exit_keeps_the_status_and_flushes(tmp_path, case):
    body, status, out, err_end = _CASES[case]
    script = tmp_path / "entry.py"
    script.write_text(_ENTRY.format(body=body), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(script), str(PLUGIN_HOOKS / "hook_core.py")], text=True,
                          capture_output=True, timeout=30)  # the thread waits 60 s: no teardown waits for it
    assert (proc.returncode, proc.stdout) == (status, out), proc.stderr
    assert proc.stderr.endswith(err_end), proc.stderr
    assert "[teardown]" not in proc.stderr
    assert ("Traceback" in proc.stderr) == (case == "raises"), proc.stderr


# ── every hook that starts a thread ends through run_and_exit or joins it ───


def _imports_threading(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Import) and any(alias.name == "threading" for alias in node.names)
               or isinstance(node, ast.ImportFrom) and node.module == "threading" for node in tree.body)


def _script_entry(tree: ast.Module) -> ast.If | None:
    """The last top-level `if __name__ == "__main__":` block."""
    blocks = [node for node in tree.body if isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
              and getattr(node.test.left, "id", None) == "__name__"]
    return blocks[-1] if blocks else None


# Hooks whose one thread can always be stood down: it is joined at interpreter exit instead
# (TestWorkflowReminderWatchdog shows it gone when the teardown starts).
_JOINED_AT_EXIT = {"plugin/hooks/workflow_reminder.py"}


def _names(node: ast.AST) -> set:
    """Every name, attribute and imported name under ``node``."""
    names = {sub.attr if isinstance(sub, ast.Attribute) else getattr(sub, "id", None) for sub in ast.walk(node)}
    return names | {alias.name for sub in ast.walk(node) if isinstance(sub, ast.ImportFrom) for alias in sub.names}


def test_every_hook_that_starts_a_thread_ends_through_run_and_exit_or_joins_it():
    ends = {}
    for path in sorted([*PLUGIN_HOOKS.glob("*.py"), *CODEX_HOOKS.glob("*.py")]):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        entry, name = _script_entry(tree), path.relative_to(ROOT).as_posix()
        if entry is not None and _imports_threading(tree):
            ends[name] = ("atexit" in _names(tree) if name in _JOINED_AT_EXIT
                          else "run_and_exit" in _names(entry))
    assert _JOINED_AT_EXIT <= ends.keys(), "a hook listed as joining its thread no longer starts one"
    assert all(ends.values()), {path: ok for path, ok in ends.items() if not ok}
