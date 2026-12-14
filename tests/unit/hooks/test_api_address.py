"""Clients reach the local API at the one address hook_core spells (I30b).

The API listens on 127.0.0.1 only. Clients used to ask for "localhost", and Windows
resolves that to ::1 first: every hook call waited about two seconds for the
refusal before it tried 127.0.0.1 (docs/atomic-install-design.md §8 item 32).

The hooks run as the host runs them: the real ``plugin/hooks`` scripts in a child
process, the port found through the port file. An audit hook in the child records
every URL it opens and every address it connects to, so the assertions hold on any
resolver: a client that asks for "localhost" fails here on macOS and Linux too,
not only where ::1 comes first.

The address is also reached directly. With HTTP_PROXY set and NO_PROXY=localhost,
"localhost" was exempt and 127.0.0.1 is not (urllib matches NO_PROXY by name), so
a default opener hands every request to the proxy; the clients open through
hook_core's ``open_api`` / ``api_opener``, which never proxy a loopback host.

Every child's pipes carry the Windows default, the ANSI code page, and its stdout
is read as the host reads it, as UTF-8: a hook that leaves its output encoding to
the locale fails here on macOS and Linux too, not only on a Windows runner.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from testlib import home_env, serve_in_background

ROOT = Path(__file__).resolve().parents[3]
HOOKS = ROOT / "plugin" / "hooks"
CODEX_HOOKS = ROOT / "plugin" / "harness" / "codex" / "hooks"

# sitecustomize for the child: one JSON line per URL opened and per connect. With
# AITEAM_TEST_REFUSE_CONNECT set, every connect is refused before it leaves the
# process, so a hook under test can never reach a real API on this machine.
_AUDIT = """
import json, os, sys

def _audit(event, args):
    if event == "urllib.Request":
        record = {"url": args[0]}
    elif event == "socket.connect":
        address = args[1]
        record = {"connect": list(address) if isinstance(address, tuple) else str(address)}
    else:
        return
    with open(os.environ["AITEAM_TEST_AUDIT_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\\n")
    if "connect" in record and os.environ.get("AITEAM_TEST_REFUSE_CONNECT"):
        raise ConnectionRefusedError("refused by the test")

sys.addaudithook(_audit)
"""


class _Recorder(BaseHTTPRequestHandler):
    """The API: records each request and answers JSON (``answers`` by path, else ``{}``)."""

    posts: list[str] = []
    gets: list[str] = []
    answers: dict[str, dict] = {}

    def do_POST(self):  # noqa: N802 - http.server's name
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).posts.append(self.path)
        self._answer()

    def do_GET(self):  # noqa: N802 - http.server's name
        type(self).gets.append(self.path)
        self._answer()

    def _answer(self):
        body = json.dumps(type(self).answers.get(urllib.parse.urlsplit(self.path).path, {})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Proxy(BaseHTTPRequestHandler):
    """A forward proxy that records every connection and answers 502 with no body, as Clash does."""

    connections: list[tuple] = []

    def setup(self):
        type(self).connections.append(self.client_address)
        super().setup()

    def _refuse(self):
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_CONNECT = _refuse  # noqa: N815 - http.server's names

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def _serving(handler: type[BaseHTTPRequestHandler], **state):
    """``handler`` on 127.0.0.1 at a free port, with fresh class state; yields the port."""
    handler = type(handler.__name__, (handler,), state)
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = serve_in_background(server)
    try:
        yield handler, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# What a Windows child's pipes default to: the ANSI code page of the CI runners.
WINDOWS_PIPE_ENCODING = "cp1252"


def _run(argv: list[str], env: dict, *, payload: dict | None = None, cwd: Path | None = None,
         timeout: float = 30) -> subprocess.CompletedProcess:
    """``argv`` in a child as the host runs a hook: ``payload`` as JSON on stdin, stdout read as UTF-8."""
    return subprocess.run(argv, input=None if payload is None else json.dumps(payload), capture_output=True,
                          encoding="utf-8", timeout=timeout, env=env, cwd=None if cwd is None else str(cwd))


@pytest.fixture()
def child_env(tmp_path):
    """An installed machine with no AITEAM_API_URL, on Windows pipes: the hooks find the API themselves."""
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "sitecustomize.py").write_text(_AUDIT, encoding="utf-8")
    home = tmp_path / "home"
    data = home / ".aiteam"
    data.mkdir(parents=True)
    env = {key: value for key, value in os.environ.items()
           if key not in {"AITEAM_API_URL", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH"}}
    env.update(home_env(home), AITEAM_DATA_DIR=str(data), PYTHONPATH=str(audit),
               PYTHONIOENCODING=WINDOWS_PIPE_ENCODING, AITEAM_TEST_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
               NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
    return env


def _audited(env: dict) -> tuple[list[str], list[list]]:
    log = Path(env["AITEAM_TEST_AUDIT_LOG"])
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return [r["url"] for r in records if "url" in r], [r["connect"] for r in records if "connect" in r]


def _send_event(env: dict, cwd: Path) -> subprocess.CompletedProcess:
    event = {"session_id": "address-session", "cwd": str(cwd), "tool_name": "Bash",
             "tool_input": {"command": "echo address"}, "tool_use_id": "toolu_address"}
    return _run([sys.executable, str(HOOKS / "send_event.py"), "PreToolUse"], env, payload=event, cwd=cwd)


def test_send_event_reaches_the_api_at_127_0_0_1(child_env, tmp_path):
    """The real entry, the port from the port file: one POST arrives, and nothing went to ::1 first."""
    with _serving(_Recorder, posts=[]) as (api, port):
        Path(child_env["AITEAM_DATA_DIR"], "api_port.txt").write_text(str(port), encoding="utf-8")
        proc = _send_event(child_env, tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert api.posts, f"the API received nothing: {proc.stderr}"
    urls, connects = _audited(child_env)
    assert urls and {urllib.parse.urlsplit(url).hostname for url in urls} == {"127.0.0.1"}, urls
    assert connects and all(address == ["127.0.0.1", port] for address in connects), connects


# ------------------------------------------------------------------ never through a proxy

TASK_ID = "11111111-2222-4333-8444-555555555555"
PROJECT_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa"
_PROXY_NAMES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}


@pytest.fixture()
def behind_a_proxy(child_env):
    """child_env behind a recording proxy that NO_PROXY exempts only "localhost" from.

    Yields (env, proxy handler, API handler, API port); the port file names the API.
    """
    with _serving(_Proxy, connections=[]) as (proxy, proxy_port), \
            _serving(_Recorder, posts=[], gets=[], answers={}) as (api, api_port):
        env = {key: value for key, value in child_env.items() if key.lower() not in _PROXY_NAMES}
        env.update(HTTP_PROXY=f"http://127.0.0.1:{proxy_port}", http_proxy=f"http://127.0.0.1:{proxy_port}",
                   NO_PROXY="localhost", no_proxy="localhost")
        Path(env["AITEAM_DATA_DIR"], "api_port.txt").write_text(str(api_port), encoding="utf-8")
        yield env, proxy, api, api_port


def _went_direct(env: dict, proxy: type[_Proxy], api_port: int) -> None:
    _, connects = _audited(env)
    assert proxy.connections == [], f"the proxy was asked: {proxy.connections}"
    assert connects and all(address == ["127.0.0.1", api_port] for address in connects), connects


def test_send_event_posts_past_a_proxy(behind_a_proxy, tmp_path):
    """The CC entry, through hook_delivery: the POST reaches the API, the proxy sees no connection."""
    env, proxy, api, api_port = behind_a_proxy
    proc = _send_event(env, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert api.posts == ["/api/hooks/event"], proc.stderr
    _went_direct(env, proxy, api_port)


def test_the_mcp_health_check_reaches_the_api_past_a_proxy(behind_a_proxy):
    """The MCP server's probe before it starts or reuses an API: answered by the API, not the proxy."""
    env, proxy, api, api_port = behind_a_proxy
    api.answers["/api/health"] = {"status": "ok", "version": "probe"}
    env["PYTHONPATH"] = os.pathsep.join([env["PYTHONPATH"], str(ROOT / "src")])
    probe = ("import json, sys\n"
             "from aiteam.runtime.transport import open_api\n"
             "with open_api(f'http://127.0.0.1:{sys.argv[1]}/api/health', 2) as response:\n"
             "    assert json.load(response)['version'] == 'probe'\n")
    proc = _run([sys.executable, "-c", probe, str(api_port)], env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert api.gets == ["/api/health"]
    _went_direct(env, proxy, api_port)


# ANSI code pages a child's pipes default to: cp1252 (and ISO-8859-1 on POSIX) cannot
# encode the binding line, GBK (and GB18030) turns it into bytes that are not UTF-8.
ANSI_CODE_PAGES = ["cp1252", "gbk"]


@pytest.mark.parametrize("code_page", ANSI_CODE_PAGES)
def test_the_codex_task_binding_lookup_reaches_the_api_past_a_proxy(behind_a_proxy, tmp_path, code_page):
    """Codex SubagentStart opens its task lookup with extra handlers (NoRedirect): still direct.

    The verified binding then reaches the host as UTF-8, whatever the pipes default to.
    """
    env, proxy, api, api_port = behind_a_proxy
    env["PYTHONIOENCODING"] = code_page
    api.answers[f"/api/tasks/{TASK_ID}"] = {"success": True, "data": {"id": TASK_ID, "project_id": PROJECT_ID}}
    payload = {"hook_event_name": "SubagentStart", "session_id": "codex-session", "cwd": str(tmp_path),
               "task_id": TASK_ID, "project_id": PROJECT_ID}
    proc = _run([sys.executable, str(CODEX_HOOKS / "inject_subagent_context_codex.py")], env,
                payload=payload, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    # the lookup arrived: the rest is the output alone
    assert f"/api/tasks/{TASK_ID}?include_memos=false" in api.gets, proc.stderr
    assert proc.stdout, f"no document reached the host: {proc.stderr!r}"
    context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert f"task_id={TASK_ID}" in context and "派单绑定已核对" in context, context
    _went_direct(env, proxy, api_port)


# One judgement of "this machine": the API opener and the suite's guard both ask it.
LOOPBACK_HOSTS = [
    ("localhost", True), ("LOCALHOST", True), ("localhost.", True), ("LOCALHOST.", True),
    ("127.0.0.1", True), ("127.0.0.10", True), ("127.255.0.1", True), ("127.0.0.1.", True),
    ("::1", True), ("[::1]", True), ("::ffff:127.0.0.1", True),
    ("localhost.example.com", False), ("127.example", False), ("10.0.0.1", False),
    ("example.com", False), ("::2", False), ("", False), (None, False),
]


@pytest.mark.parametrize(("host", "loopback"), LOOPBACK_HOSTS, ids=[repr(host) for host, _ in LOOPBACK_HOSTS])
def test_loopback_is_judged_on_the_normalised_host(host, loopback):
    """Case, a trailing dot and IPv6 brackets do not change which machine a host names."""
    from aiteam.paths import is_loopback_host

    assert is_loopback_host(host) is loopback


OPENER_URLS = [
    ("http://localhost.:9/api/health", False), ("https://LOCALHOST.:9/api/health", False),
    ("http://[::1]:9/api/health", False), ("http://127.0.0.10:9/api/health", False),
    ("http://localhost.example.com:9/api/health", True), ("https://127.example:9/api/health", True),
]


@pytest.mark.parametrize(("url", "proxied"), OPENER_URLS, ids=[url for url, _ in OPENER_URLS])
def test_the_api_opener_proxies_only_other_hosts(monkeypatch, url, proxied):
    """The opener's proxy step, NO_PROXY empty: a loopback host stays direct, any other goes to the proxy."""
    from aiteam.hooks import hook_core

    proxy = "http://proxy.invalid:3128"
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", proxy)
    handler = hook_core._LoopbackDirectProxyHandler({"http": proxy, "https": proxy})
    request = urllib.request.Request(url)
    getattr(handler, f"{request.type}_open")(request)
    assert (request.host == "proxy.invalid:3128") is proxied, request.host


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_the_suite_refuses_the_live_api_however_it_is_named(isolation_refusals, host):
    """tests/conftest.py: a connect to this machine's API port is refused before it leaves the process."""
    from aiteam.paths import DEFAULT_API_PORT

    before = len(isolation_refusals)
    with socket.socket() as sock, pytest.raises(PermissionError, match="live OS API"):
        sock.connect((host, DEFAULT_API_PORT))
    assert len(isolation_refusals) == before + 1
    del isolation_refusals[before:]  # provoked on purpose: not a leak of this test


# What a hook cannot run without, unlike hook_core and user_notice: workflow_reminder reads every line through
# shell_lexer, split out of it.
_PARTS = {"workflow_reminder.py": ("shell_lexer.py",)}


def _alone(tmp_path: Path, name: str) -> Path:
    """``name`` copied into a folder of its own: no hook_core.py, no user_notice.py beside it."""
    folder = tmp_path / f"alone-{name}"
    folder.mkdir()
    for part in _PARTS.get(name, ()):
        shutil.copy2(HOOKS / part, folder / part)
    return Path(shutil.copy2(HOOKS / name, folder / name))


def test_copies_kept_for_running_without_hook_core_are_its_address(child_env, tmp_path):
    """send_event and user_notice keep one copy of the default each; it is hook_core's, by value."""
    from aiteam.hooks import hook_core  # byte-identical to plugin/hooks/hook_core.py (I1)

    expected = hook_core.api_url_for(hook_core.DEFAULT_API_PORT)
    probe = ("import importlib.util, sys\n"
             "spec = importlib.util.spec_from_file_location('alone', sys.argv[1])\n"
             "module = importlib.util.module_from_spec(spec)\n"
             "spec.loader.exec_module(module)\n"
             "print(getattr(module, sys.argv[2])())\n")
    for name, resolver in (("send_event.py", "_get_api_url"), ("user_notice.py", "api_url")):
        proc = _run([sys.executable, "-c", probe, str(_alone(tmp_path, name)), resolver], child_env)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == expected, name


# The hooks that reach the API through their own wrapper around hook_core, each with
# the arguments and event its registration gives it (plugin/hooks/hooks.json).
WRAPPER_HOOKS = [
    ("channel_unread.py", ["leader-cc"], "UserPromptSubmit"),
    ("deep_review_link.py", [], "PostToolUse"),
    ("inject_subagent_context.py", [], "SubagentStart"),
    ("permission_denied_recovery.py", [], "PermissionDenied"),
    ("session_bootstrap.py", [], "SessionStart"),
    ("turn_end_guard.py", [], "Stop"),
    ("turn_end_guard.py", ["user-prompt"], "UserPromptSubmit"),
    ("workflow_reminder.py", ["PreToolUse"], "PreToolUse"),
]


@pytest.mark.parametrize(("name", "argv", "event"), WRAPPER_HOOKS,
                         ids=[f"{name}{'-' + argv[0] if argv else ''}" for name, argv, _ in WRAPPER_HOOKS])
def test_wrapper_hooks_without_hook_core_stay_quiet(child_env, tmp_path, name, argv, event):
    """Without hook_core nothing can be located, the API included: no call, no traceback, exit 0."""
    child_env["AITEAM_TEST_REFUSE_CONNECT"] = "1"
    payload = {"session_id": "alone-session", "hook_event_name": event, "cwd": str(tmp_path),
               "transcript_path": str(tmp_path / "transcript.jsonl"), "prompt": "hello",
               "tool_name": "mcp__ai-team-os__report_save", "tool_input": {"title": "t"},
               "tool_response": {"report_id": "r"}, "agent_id": "a", "agent_type": "general-purpose"}
    proc = _run([sys.executable, str(_alone(tmp_path, name)), *argv], child_env, payload=payload, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr, proc.stderr
    urls, connects = _audited(child_env)
    assert connects == [], f"{name} connected without an address: {connects} {urls}"
