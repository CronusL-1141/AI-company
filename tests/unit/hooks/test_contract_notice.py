"""Interface contract refusals through the user-facing Claude Code and Codex hooks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from testlib import serve_in_background

from aiteam.api.contract import refusal
from aiteam.clock import utc_now
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER, CONTRACT_NEEDS_HEADER, CONTRACT_REFUSED_STATUS
from aiteam.services.notices import ledger
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import ContractWindow, PendingRequest, PendingResponse, RuntimeSource

from ._notice_fakes import PLUGIN_HOOKS, ROOT, FakeApi, data_dir, hook_env, local_records, output
from .test_data_dir_notices import CONFLICT, _db, _start

PENDING = "/api/notices/pending"
RESOLVE = "/api/context/resolve"
CODEX_HOOKS = ROOT / "plugin/harness/codex/hooks"
HOOKS = {
    "cc": (PLUGIN_HOOKS, "session_bootstrap.py", "channel_unread.py", "leader-cc"),
    "codex": (CODEX_HOOKS, "session_bootstrap_codex.py", "channel_unread_codex.py", "leader-codex"),
}
HOOK_LINE = "[AI Team OS] "
RECOVERED = HOOK_LINE + "正常服务已恢复"
SERVICE_VERSION = "9.8.7"


@pytest.fixture()
def listener():
    requests: list[str] = []
    replies = {}
    service = {"window": None, "only": "", "provider": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802 - health is available to all contract generations
            self._reply(*replies.get(self.path, (404, {"detail": "Not Found"})))

        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler dispatch
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(self.path)
            if self.path == PENDING:
                PendingRequest.model_validate(body)
            if self.path == RESOLVE and service.get("barrier"):
                service["barrier"].wait(timeout=10)
            window = service["window"]
            rejected = None
            if window is not None and service["only"] in ("", self.path):
                rejected = refusal(
                    self.headers.get(CONTRACT_HEADER), self.headers.get(CONTRACT_NEEDS_HEADER),
                    window, service_version=SERVICE_VERSION, provider=service["provider"],
                )
            if rejected is not None:
                status, document = CONTRACT_REFUSED_STATUS, rejected.model_dump(mode="json")
            else:
                status, document = replies.get(self.path, (404, {"detail": "Not Found"}))
            self._reply(status, document)

        def _reply(self, status, document):
            data = json.dumps(document).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A parallel brief request may end when the refusal has already reached the hook.

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = serve_in_background(server)
        try:
            yield f"http://127.0.0.1:{server.server_port}", service, requests, replies
        finally:
            server.shutdown()
            thread.join()


def _run_hook(host, event, home, url, *, session="contract-notice", language="zh_CN.UTF-8", codex_home=None):
    directory, start, prompt, reader = HOOKS[host]
    hook = [start] if event == "SessionStart" else [prompt, reader]
    payload = {"session_id": session, "cwd": str(home), "source": "startup", "prompt": "hi"}
    env = hook_env(
        home, url, language=language, AITEAM_DATA_DIR=str(data_dir(home)),
        AITEAM_DB_PATH=str(data_dir(home) / "test.db"),
        CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(codex_home or home / ".codex"),
        XDG_STATE_HOME=str(home / ".local/state"), AITEAM_UNREAD_AUDIT_PATH=str(home / "unread.jsonl"),
        AITEAM_LAUNCH_ID="",
    )
    result = subprocess.run(
        [sys.executable, str(directory / hook[0]), *hook[1:]], input=json.dumps(payload),
        text=True, encoding="utf-8", capture_output=True, env=env, cwd=home, timeout=15,
    )
    assert result.returncode == 0 and "Traceback" not in result.stderr, result.stderr
    return output(result.stdout)


def test_codex_start_and_prompt_report_the_installation_of_this_invocation(tmp_path):
    # Given a session resumed from a second Codex installation, the OS data is still shared.
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with FakeApi() as api:
        # When the start and prompt hooks run, each reports its own home to the local API.
        _run_hook("codex", "SessionStart", tmp_path, api.url, codex_home=first)
        _run_hook("codex", "UserPromptSubmit", tmp_path, api.url, codex_home=second)
        start, prompt = api.pending_bodies()
    # Then Claude's binding and the previous invocation's home cannot select the installation.
    assert start["facts"]["codex_home_dir"] == str(first)
    assert prompt["facts"]["codex_home_dir"] == str(second)
    assert not start["facts"]["config_dir"] and not prompt["facts"]["config_dir"]


def _assert_repair(document, *expected):
    line = document.get("systemMessage", "")
    context = document.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert line.startswith(HOOK_LINE), document
    assert len(line.splitlines()) == 1
    assert sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in line) <= 160
    assert all(fragment in line for fragment in expected), line
    assert line in context
    assert "服务未启动" not in line and "服务正在启动" not in line
    return context


@pytest.mark.parametrize("host", HOOKS)
def test_prompt_shows_the_contract_repair_returned_by_the_pending_endpoint(host, tmp_path, listener):
    # Given an installed hook and a running service requiring a newer client,
    # when the actual prompt hook asks for notices,
    # then it shows one actionable line to the user and its wording to the model.
    url, service, requests, _ = listener
    service["window"] = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    document = _run_hook(host, "UserPromptSubmit", tmp_path, url)
    _assert_repair(document, "更新", "本会话")
    assert requests.count(PENDING) == 1
    # Claude Code starts its brief lookup in parallel. A refusal does not launch the old badge lookup.
    allowed = {PENDING, RESOLVE} if host == "cc" else {PENDING}
    assert set(requests) <= allowed and len(requests) == len(set(requests))
    assert not (data_dir(tmp_path) / f"notice-api-down.{host}").exists()


# Codex's start reports itself beside its first question; Claude Code's has a hook of its own for that.
@pytest.mark.parametrize(("host", "asked"), [("cc", {RESOLVE}), ("codex", {PENDING, "/api/hooks/event"})])
def test_session_start_shows_the_refusal_once_across_following_prompts(host, asked, tmp_path, listener):
    # Given a running service too old for the installed client,
    # when a session starts and then submits two prompts,
    # then the start shows which installation to update and the prompts stay quiet.
    url, service, requests, replies = listener
    service["window"] = ContractWindow(current=API_CONTRACT - 1, oldest_client=API_CONTRACT - 1)
    start = _run_hook(host, "SessionStart", tmp_path, url)
    _assert_repair(start, "更新", "提供本机服务")
    assert set(requests) == asked and len(requests) == len(asked)
    for _ in range(2):
        prompt = _run_hook(host, "UserPromptSubmit", tmp_path, url)
        assert "systemMessage" not in prompt, prompt
    assert not (data_dir(tmp_path) / f"notice-api-down.{host}").exists()

    # Once compatibility is restored, ordinary notices still arrive with the owed start.
    window = service["window"]
    service["window"] = None
    replies[PENDING] = (200, PendingResponse(language="zh", user_text=RECOVERED).model_dump(mode="json"))
    replies[RESOLVE] = (200, {"project_id": "", "project_name": ""})
    repaired = _run_hook(host, "UserPromptSubmit", tmp_path, url)
    assert RECOVERED in repaired["systemMessage"]
    service["window"] = window
    _assert_repair(_run_hook(host, "UserPromptSubmit", tmp_path, url), "更新", "提供本机服务")


def test_one_thread_remembers_refusals_and_recovery_per_codex_installation(tmp_path, listener):
    # Given one thread, one OS data directory and two Codex installations refused identically.
    url, service, requests, replies = listener
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    window = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    service["window"] = window

    def run(home, event="UserPromptSubmit"):
        return _run_hook("codex", event, tmp_path, url, codex_home=home)

    # When the user switches A -> B -> A, each installation gets one repair instruction.
    _assert_repair(run(first, "SessionStart"), "更新", "本会话")
    assert "systemMessage" not in run(first)
    _assert_repair(run(second), "更新", "本会话")
    assert "systemMessage" not in run(first, "SessionStart")
    assert "systemMessage" not in run(second)

    # Then a successful request by B makes only B eligible for a future refusal.
    service["window"] = None
    replies[PENDING] = (200, PendingResponse(language="zh").model_dump(mode="json"))
    assert "systemMessage" not in run(second)
    service["window"] = window
    assert "systemMessage" not in run(first)
    _assert_repair(run(second), "更新", "本会话")
    assert requests.count(PENDING) == 8


@pytest.mark.skipif(os.name != "posix", reason="directory aliases use a local symbolic link")
def test_an_alias_to_the_same_codex_home_does_not_repeat_a_refusal(tmp_path, listener):
    # Given a new spelling of one installation, the thread still has the same repair to perform.
    home, alias = tmp_path / "home", tmp_path / "alias"
    home.mkdir()
    alias.symlink_to(home, target_is_directory=True)
    url, service, _, _ = listener
    service["window"] = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    _assert_repair(_run_hook("codex", "SessionStart", tmp_path, url, codex_home=alias), "更新", "本会话")
    assert "systemMessage" not in _run_hook("codex", "UserPromptSubmit", tmp_path, url, codex_home=home)


def _conflicting_installations(home):
    _db(home / ".aiteam/aiteam.db", 9)
    _db(home / ".claude/data/ai-team-os/aiteam.db", 8)


@pytest.mark.parametrize("endpoint", [RESOLVE, PENDING], ids=["resolve", "pending"])
async def test_cc_start_delivers_local_warnings_with_a_refusal_and_records_only_those_shown(
    tmp_path, listener, endpoint,
):
    # Given a conflict and a service that can also report a different data directory.
    url, service, requests, replies = listener
    home = tmp_path / "home"
    env = hook_env(home, url)
    _conflicting_installations(home)
    service.update(window=ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1), only=endpoint)
    replies[RESOLVE] = (200, {"project_id": "", "project_name": ""})
    replies["/api/health"] = (200, {"status": "ok", "data_dir": str(tmp_path / "service")})

    # When resolution or the notice request refuses the installed client, one document carries all due lines.
    document = _start(home, env)
    assert requests.count(endpoint) == 1
    text = document["systemMessage"]
    context = document["hookSpecificOutput"]["additionalContext"]
    assert "接口不兼容" in text and "接口不兼容" in context
    assert CONFLICT in text and "user_version 9" in context and "user_version 8" in context
    expected = {"data_dir_conflict"}
    if endpoint == PENDING:
        assert "不是同一个数据目录" in text and str(tmp_path / "service") in context
        expected.add("data_dir_split")
    assert len(text.splitlines()) == len(expected) + 1
    assert "systemMessage" not in _start(home, env)

    # Then recovery imports one receipt per written warning, still confirmed after the database reopens.
    records = local_records(home)
    shown = [row for row in records if row.get("displayed")]
    assert len(shown) == len(expected) and {row["catalog_id"] for row in shown} == expected
    db = f"sqlite+aiosqlite:///{tmp_path / 'receipts.db'}"
    repo = StorageRepository(db)
    await repo.init_db()
    try:
        await ledger.import_local_records(repo, "cc", records, utc_now())
    finally:
        await close_db()
    try:
        rows = await StorageRepository(db).list_notice_deliveries(host="cc", session_id="s1")
        assert {row.key for row in rows} == {record["key"] for record in shown}
        assert len(rows) == len(shown) and all(row.emitted_at and row.confirmed_at for row in rows)
    finally:
        await close_db()


def test_repeated_refusal_does_not_hide_a_new_local_warning(tmp_path, listener):
    # Given a refusal has already reached this session, a later start discovers a second database.
    url, service, _, _ = listener
    home = tmp_path / "home"
    env = hook_env(home, url)
    service["window"] = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    assert "接口不兼容" in _start(home, env)["systemMessage"]
    _conflicting_installations(home)
    # Only the refusal has been seen. The new warning still reaches the user and the model.
    again = _start(home, env)
    assert CONFLICT in again["systemMessage"] and "接口不兼容" not in again["systemMessage"]
    assert "user_version 9" in again["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" not in _start(home, env)


@pytest.mark.skipif(os.name != "posix", reason="process-shared directory lock uses flock")
def test_concurrent_starts_emit_each_warning_once_for_one_session(tmp_path, listener):
    # Both hooks see the same conflict before either receives the rejection.
    url, service, requests, _ = listener
    home = tmp_path / "home"
    env = hook_env(home, url)
    _conflicting_installations(home)
    service.update(window=ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1),
                   barrier=threading.Barrier(2))
    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(lambda _: _start(home, env), range(2)))
    assert requests.count(RESOLVE) == 2
    messages = [doc["systemMessage"] for doc in outputs if doc.get("systemMessage")]
    assert len(messages) == 1 and CONFLICT in messages[0] and "接口不兼容" in messages[0]
    assert len(local_records(home)) == 1


@pytest.mark.parametrize("interrupt", ["exit", "flush", "short"])
def test_unwritten_start_is_retried_without_any_false_receipt(tmp_path, listener, interrupt):
    # Given a process that cannot finish its only stdout write.
    url, service, _, _ = listener
    home = tmp_path / "home"
    env = hook_env(home, url)
    _conflicting_installations(home)
    service["window"] = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    broken_output = """
import os, runpy, sys
class Output:
    def reconfigure(self, **kwargs): pass
    def write(self, data):
        if sys.argv[-1] == 'exit':
            os._exit(73)
        return 0 if sys.argv[-1] == 'short' else len(data)
    def flush(self):
        if sys.argv[-1] == 'flush':
            raise OSError('output unavailable')
original = sys.stdout
sys.stdout = Output()
try:
    runpy.run_path(sys.argv[1], run_name='__main__')
finally:
    sys.stdout = original
"""
    start = PLUGIN_HOOKS / "session_bootstrap.py"
    failed = subprocess.run([sys.executable, "-c", broken_output, str(start), interrupt],
                            input=json.dumps({"session_id": "s1", "cwd": str(home), "source": "startup"}),
                            text=True, capture_output=True, cwd=home, env=env, timeout=15)
    assert failed.returncode == (73 if interrupt == "exit" else 0), failed.stderr
    if interrupt != "exit":
        assert "emit failed" in failed.stderr
    # Neither the local warning nor the refusal was delivered. The same session still needs both.
    assert not failed.stdout and not local_records(home)
    again = _start(home, env)
    assert CONFLICT in again["systemMessage"] and "接口不兼容" in again["systemMessage"]
    assert len(local_records(home)) == 1
    assert "systemMessage" not in _start(home, env)


def test_cc_start_shows_a_refusal_when_the_pending_request_itself_is_refused(tmp_path, listener):
    # Given that project resolution succeeds, a refused ledger fetch still reaches the user.
    url, service, requests, replies = listener
    service.update(window=ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1), only=PENDING)
    replies[RESOLVE] = (200, {"project_id": "", "project_name": ""})
    _assert_repair(_run_hook("cc", "SessionStart", tmp_path, url), "更新", "本会话")
    assert requests == [RESOLVE, PENDING]


@pytest.mark.parametrize("language", ["en_US.UTF-8", "zh_CN.UTF-8"], ids=["en", "zh-long-source-path"])
def test_long_refusal_keeps_the_repair_action_in_the_users_language(language, tmp_path, listener):
    url, service, _, _ = listener
    generation = API_CONTRACT - 1
    window = ContractWindow(current=generation, oldest_client=generation)
    checkout = tmp_path.joinpath(*(["long  source path"] * 30))
    provider = RuntimeSource(kind="source", code_root=str(checkout / "src"), python=sys.executable)
    service.update(window=window, provider=provider)
    document = _run_hook("codex", "UserPromptSubmit", tmp_path, url, language=language)
    expected = (
        ("source install", f"API {generation}", "Update", "then restart")
        if language.startswith("en") else ("源码安装", f"接口 {generation}", "更新提供本机服务", "再重启")
    )
    context = _assert_repair(document, SERVICE_VERSION, *expected)
    guidance = refusal(str(API_CONTRACT), None, window, service_version=SERVICE_VERSION, provider=provider).detail
    assert str(checkout) in context and guidance in context


@pytest.mark.parametrize("language", ["en_US.UTF-8", "zh_CN.UTF-8"], ids=["en", "zh"])
def test_newer_desktop_service_identifies_itself_and_directs_the_client_update(language, tmp_path, listener):
    url, service, _, _ = listener
    generation = API_CONTRACT + 1
    service.update(
        window=ContractWindow(current=generation, oldest_client=generation),
        provider=RuntimeSource(kind="desktop", code_root=str(tmp_path), python=sys.executable),
    )
    document = _run_hook("cc", "SessionStart", tmp_path, url, language=language)
    expected = (
        ("desktop app", f"API {generation}", "Update this session", "reopen")
        if language.startswith("en") else ("桌面应用", f"接口 {generation}", "更新本会话", "再重开")
    )
    context = _assert_repair(document, SERVICE_VERSION, *expected)
    assert str(tmp_path) in context


@pytest.mark.parametrize(("fields", "repair"), [
    ({"reason": "service_too_old"}, "Update the service"),
    ({}, "aiteam service status"),
], ids=["service-reason", "no-direction"])
def test_an_incomplete_refusal_preserves_its_guidance_and_chooses_a_safe_action(fields, repair, tmp_path, listener):
    url, _, _, replies = listener
    detail = "The service's original guidance."
    document = {"error": "contract_mismatch", "detail": detail, **fields}
    replies[PENDING] = (CONTRACT_REFUSED_STATUS, document)
    result = _run_hook("codex", "UserPromptSubmit", tmp_path, url, language="en_US.UTF-8")
    context = _assert_repair(result, repair)
    assert detail in context
