"""hook_core 与 CC 入口 send_event 等价——差分测试的第一段。

`send_event.py` 的字节由 I1c 冻结（`scripts/hook_entry_freeze.json`，改动只走核心 PR、
同批重算 golden 并人审），Codex 入口要复用它的加工逻辑，于是那几块被**逐字复制**进
`hook_core.py`。复制的代价是两份代码会各自漂移，而漂移的方式恰恰是最难看出来的那种：
两边都能跑，只是发出去的载荷不一样了。

所以等价性在这里被做成机检，三道：

1. **行为等价**：同一条 stdin 分别过 (a) 真的 `send_event.py` 子进程、(b) 进程内
   `hook_core` 的共享块 + `send_event` 自己的 CC 专有块，两条路径 POST 出去的 body
   **逐字节相等**。共享块之外的东西两边同源，所以差异只可能来自共享块——这正是要盯
   的地方。inert 早退的载荷两侧都必须"根本没有 body"。
2. **文本等价**：`hook_core` 里每个提取块的源码文本，必须仍原样出现在 `send_event.py`
   里。行为等价管不住注释和常量说明，而下一个改这两个文件的人，读的就是注释。
3. **路径段同一**：数据目录与 Claude Code 配置目录只在 hook_core 的路径段里拼写（I30），
   入口不复制它，而是只取三个名字；取的就是同一个对象，取的面也钉死在这三个名字上。

语料是 `tests/fixtures/cc-hooks/synthetic-*.jsonl`，覆盖 send_event 全部边界分支
（截断、剥离、compact 测长、inert 早退、cwd 补全、CC 团队名注入），分支是否真的走到
由 `scripts/compute_cc_hook_golden.py` 实跑观测校验，不是声明了就算。
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from testlib import home_env

ROOT = Path(__file__).resolve().parents[3]
HOOKS_DIR = ROOT / "plugin" / "hooks"
HOOK = HOOKS_DIR / "send_event.py"

_spec = importlib.util.spec_from_file_location(
    "compute_cc_hook_golden", ROOT / "scripts" / "compute_cc_hook_golden.py"
)
ccg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ccg)


def _hook_modules():
    """hook_core and send_event of their own, straight out of plugin/hooks.

    hook_core first: the entry binds the path section of whatever hook_core it
    finds loaded. What was loaded under the two names is put back: once the API is
    imported, "hook_core" is the package's own module (cc_config_scope), which the
    whole process shares and must not be reloaded.
    """
    held = {name: sys.modules.pop(name, None) for name in ("hook_core", "send_event")}
    sys.path.insert(0, str(HOOKS_DIR))
    try:
        hook_core = importlib.import_module("hook_core")
        send_event = importlib.import_module("send_event")
        return send_event, hook_core
    finally:
        sys.path.pop(0)
        for name, module in held.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


send_event, hook_core = _hook_modules()
ROWS = [r for r in ccg.load_corpus() if r.get("stage") == "stdin"]
CASE_IDS = [r["case_id"] for r in ROWS]


class _Recorder(BaseHTTPRequestHandler):
    bodies: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - name fixed by BaseHTTPRequestHandler
        length = int(self.headers.get("Content-Length", "0"))
        _Recorder.bodies.append(self.rfile.read(length).decode("utf-8"))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *args) -> None:
        return


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    """一台记录用 stub + 一个受控的 HOME/cwd，两条路径共用同一套外部条件。"""
    home = tmp_path_factory.mktemp("cc-home").resolve()
    work = tmp_path_factory.mktemp("cc-cwd").resolve()
    seed_session = next(
        (r["payload"].get("session_id", "") for r in ROWS if "cc_team_injected" in r.get("branches", [])),
        "",
    )
    ccg._seed_home(home, seed_session)

    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    api_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield {"api_url": api_url, "home": str(home), "work": str(work)}
    finally:
        server.shutdown()
        server.server_close()


def _normalized(raw: str | None, harness: dict) -> str | None:
    if raw is None:
        return None
    return ccg._normalize_body(raw, harness["work"], harness["home"])


def _subprocess_body(row: dict, harness: dict) -> str | None:
    """旧路径：真的跑一遍 send_event.py，抓它 POST 出去的原文。"""
    env = {**os.environ, "AITEAM_API_URL": harness["api_url"], **home_env(harness["home"])}
    env.pop("CLAUDE_PLUGIN_ROOT", None)  # 别让备份链避让在测试里开火
    _Recorder.bodies.clear()
    proc = subprocess.run(
        [sys.executable, str(HOOK), row["argv_event"]],
        input=json.dumps(row["payload"], ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", timeout=60, env=env, cwd=harness["work"],
    )
    assert proc.returncode == 0, f"{row['case_id']}: hook 退出码 {proc.returncode}\n{proc.stderr}"
    assert len(_Recorder.bodies) <= 1, f"{row['case_id']}: 一次调用发了 {len(_Recorder.bodies)} 个 body"
    return _normalized(_Recorder.bodies[0] if _Recorder.bodies else None, harness)


def _inprocess_body(row: dict, harness: dict) -> str | None:
    """新路径：共享块取自 hook_core，CC 专有块仍取自 send_event 本身。

    照抄 send_event.main() 的动作顺序：argv 补事件名 → inert 早退 → 注入 CC 团队名
    → 补 cwd → 截断 → POST。顺序错了键序就错了，body 也就不再逐字节相等。
    """
    home = home_env(harness["home"])
    saved_home, saved_cwd = {name: os.environ.get(name) for name in home}, os.getcwd()
    os.environ.update(home)
    os.chdir(harness["work"])
    try:
        payload = json.loads(json.dumps(row["payload"], ensure_ascii=False))
        if "hook_event_name" not in payload:
            payload["hook_event_name"] = row["argv_event"]
        event_name = payload.get("hook_event_name", "")

        if send_event._is_inert(event_name, payload):
            return None

        if event_name in ("SubagentStart", "SubagentStop") and "cc_team_name" not in payload:
            cc_team = send_event._resolve_cc_team_name(payload.get("session_id", ""))
            if cc_team:
                payload["cc_team_name"] = cc_team

        if "cwd" not in payload:
            payload["cwd"] = os.getcwd()

        payload = hook_core.trim_payload(payload)

        _Recorder.bodies.clear()
        state = hook_core.post_event(payload, harness["api_url"])
        assert state == hook_core.HookPostState.POSTED, f"{row['case_id']}: post_event 返回 {state}"
        assert len(_Recorder.bodies) == 1
        return _normalized(_Recorder.bodies[0], harness)
    finally:
        os.chdir(saved_cwd)
        for name, value in saved_home.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


# ------------------------------------------------------------------ 行为等价


@pytest.mark.parametrize("row", ROWS, ids=CASE_IDS)
def test_post_body_is_byte_identical(row, harness):
    old = _subprocess_body(row, harness)
    new = _inprocess_body(row, harness)
    if old is None or new is None:
        assert old == new, (
            f"{row['case_id']}: 一侧发了 body 另一侧没发（旧={old is not None} 新={new is not None}）"
        )
        return
    assert old == new, f"{row['case_id']}: 两条路径的 POST body 不同"


def test_every_branch_is_actually_exercised(harness):
    """语料声明的覆盖不算数，实跑观测到的才算。"""
    observed: set[str] = set()
    for row in ROWS:
        body = _subprocess_body(row, harness)
        observed |= set(ccg._observe_branches(row["payload"], json.loads(body) if body else None))
    missing = set(ccg.REQUIRED_BRANCHES) - observed
    assert not missing, f"这些 send_event 分支没有任何语料走到：{sorted(missing)}"


def test_inert_rows_reach_neither_path(harness):
    """inert 早退必须是"根本没发"，不是"发了个空的"——发出去就已经付了代价。"""
    inert = [r for r in ROWS if "inert_dropped" in r.get("branches", [])]
    assert inert, "语料里没有 inert 用例，这条纪律就没被测到"
    for row in inert:
        assert _subprocess_body(row, harness) is None
        assert _inprocess_body(row, harness) is None


def test_post_event_reports_an_unreachable_api(harness):
    """OS 没在跑是常态，不是异常：写 stderr、返回状态、绝不抛给宿主。"""
    state = hook_core.post_event({"hook_event_name": "Stop"}, "http://127.0.0.1:9")
    assert state == hook_core.HookPostState.POST_UNREACHABLE


# ------------------------------------------------------------------ 文本等价


def test_extracted_blocks_are_still_verbatim():
    """每个提取块的源码文本必须仍原样出现在 send_event.py 里。

    行为等价管不住注释。而 ESSENTIAL_FIELDS 那几段注释记的是"某个字段为什么必须留
    下"的血泪史（wf_id 提取、主会话 transcript 兜底），漂了就等于把理由弄丢了。

    服务端直接调用的两个函数在这里是公开名，冻结的原件里仍带下划线，比较前换回去。
    """
    entry_source = HOOK.read_text(encoding="utf-8")
    for func in (hook_core._get_api_url, hook_core.trim_payload, hook_core.fit_body, hook_core._replace_by_stub):
        block = re.sub(r"\b(trim_payload|fit_body)\b", r"_\1", inspect.getsource(func))
        assert block in entry_source, f"{func.__name__} 与 send_event.py 里的原件已不同"


# What the entry takes from hook_core: the path section, nothing else (the API's
# address included, I30b).
PATH_SECTION = frozenset({"DataDirMissing", "api_port_file", "cc_config_dir", "DEFAULT_API_PORT", "api_url_for"})


def test_entry_locations_are_the_path_section():
    """原先按值钉 `_PORT_FILE`；路径改由解析器给出后，按身份钉：入口用的端口文件、
    缺目录异常、配置目录与 API 地址，就是 hook_core 路径段里的那几个对象，不是第二份拼写。

    加上 `_get_api_url` 逐字相同，两边找 API 的方式就只可能一致。
    """
    for name in sorted(PATH_SECTION):
        assert getattr(send_event, name) is getattr(hook_core, name), f"send_event.{name} 不是 hook_core 的那一个"


def test_entry_takes_only_the_path_section_from_hook_core():
    """send_event 从 hook_core 只取路径段的五个名字，载荷加工仍是入口里的逐字副本。

    解冻前这里断言 send_event 根本不提 hook_core，好让冻结档说得出「CC 一个字节没动」。
    路径只许在 hook_core 拼写（I30，地址 I30b）之后，入口必须依赖它的路径段；依赖面就钉在这五个
    名字上：多取一个，hook_core 的改动就能绕过冻结档与 golden 人审，悄悄改掉 CC 的载荷。
    """
    tree = ast.parse(HOOK.read_text(encoding="utf-8"))
    taken = {node.attr for node in ast.walk(tree)
             if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "_core"}
    assert taken == PATH_SECTION
    imported = [node.lineno for node in ast.walk(tree)
                if (isinstance(node, ast.ImportFrom) and node.module == "hook_core")
                or (isinstance(node, ast.Import) and any(a.name == "hook_core" for a in node.names))]
    assert imported == [], f"send_event.py 第 {imported} 行直接 import 了 hook_core，绕过了只取路径段的约束"


def test_extracted_constants_match_the_entry():
    """常量按值对钉——注释可以各自成文，取值不许分家。"""
    assert hook_core.MAX_FIELD_LEN == send_event.MAX_FIELD_LEN
    assert hook_core.MAX_PAYLOAD_BYTES == send_event.MAX_PAYLOAD_BYTES
    assert hook_core.LARGE_FIELDS == send_event.LARGE_FIELDS
    assert hook_core.ESSENTIAL_FIELDS == send_event.ESSENTIAL_FIELDS
    assert hook_core.MAX_BODY_BYTES == send_event.MAX_BODY_BYTES
    assert hook_core.UNCUT_FIELDS == send_event.UNCUT_FIELDS
    assert (hook_core.FIT_MARGIN_BYTES, hook_core.HEAD_BYTES, hook_core.SKELETON_FIELDS) == (
        send_event.FIT_MARGIN_BYTES, send_event.HEAD_BYTES, send_event.SKELETON_FIELDS)


@pytest.fixture()
def small_limit(monkeypatch):
    monkeypatch.setattr(hook_core, "MAX_BODY_BYTES", 3000)
    monkeypatch.setattr(hook_core, "FIT_MARGIN_BYTES", 100)
    monkeypatch.setattr(hook_core, "HEAD_BYTES", 40)


def _failure(**fields) -> dict:
    return {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_use_id": "toolu_1",
            "tool_name": "Write", "error": "E" * 150, "is_interrupt": True, "duration_ms": 7, "cwd": "/w", **fields}


def test_fit_body_replaces_large_sub_fields_and_keeps_small_ones(small_limit):
    body = _failure(tool_input={"file_path": "/x", "content": "\u00e9" * 800})
    data = hook_core.fit_body(body, "PostToolUseFailure")
    sent = json.loads(data)
    assert len(data) <= 3000 - 100
    assert {k: sent[k] for k in ("tool_use_id", "error", "is_interrupt", "duration_ms", "cwd")} == {
        "tool_use_id": "toolu_1", "error": "E" * 150, "is_interrupt": True, "duration_ms": 7, "cwd": "/w"}
    text = json.dumps("\u00e9" * 800)
    assert sent["tool_input"] == {"file_path": "/x", "content": {"_truncated": True, "bytes": len(text),
                                                                  "head": text[:40]}}
    assert body["tool_input"]["content"] == "\u00e9" * 800, "the caller's body is never cut"


def test_fit_body_replaces_a_whole_field_when_its_sub_fields_are_all_small(small_limit):
    many = {f"k{i}": "x" * 60 for i in range(100)}
    sent = json.loads(hook_core.fit_body(_failure(tool_input=many), "PostToolUseFailure"))
    assert sent["tool_input"]["_truncated"] is True and sent["tool_input"]["bytes"] == len(json.dumps(many))


def test_fit_body_sends_the_skeleton_when_kept_fields_alone_are_over(small_limit):
    sent = json.loads(hook_core.fit_body(_failure(cwd=["x" * 100] * 50, tool_input={"file_path": "/x"}),
                                          "PostToolUseFailure"))
    assert set(sent) <= set(hook_core.SKELETON_FIELDS) and sent["tool_use_id"] == "toolu_1"
    assert (sent["error"], sent["is_interrupt"], sent["duration_ms"]) == ("E" * 150, True, 7)


def test_fit_body_drops_an_event_whose_skeleton_is_over(small_limit):
    assert hook_core.fit_body(_failure(agent_type=["x" * 100] * 50), "PostToolUseFailure") is None


def test_fit_body_leaves_a_body_within_the_limit_byte_for_byte():
    body = {"hook_event_name": "PostToolUse", "session_id": "s", "tool_input": {"command": "\u00e9\"x"}}
    assert hook_core.fit_body(body, "PostToolUse") == json.dumps(body).encode("utf-8")


def test_fitting_short_escaped_strings_takes_little_time():
    """Codex review 2 of 9ea638b7: ~2.13 MB of short strings needing escapes once took over 5 s."""
    body = {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_use_id": "toolu_1",
            "tool_name": "MultiEdit", "error": "Exit code 1", "is_interrupt": False, "duration_ms": 40,
            "tool_input": {"edits": ["\u00e9\"\\\u00f1"] * 107_000}}
    assert len(json.dumps(body)) > 2_100_000
    started = time.process_time()
    data = hook_core.fit_body(body, "PostToolUseFailure")
    took = time.process_time() - started
    assert len(data) <= hook_core.MAX_BODY_BYTES and json.loads(data)["error"] == "Exit code 1"
    assert took < 0.1, f"fitting took {took * 1000:.0f} ms of CPU"


def test_body_limit_is_the_apis():
    """A body the hook lets through at MAX_BODY_BYTES must not be one the API refuses with 413."""
    from aiteam.api import middleware

    assert hook_core.MAX_BODY_BYTES == middleware._MAX_BODY_BYTES


def test_hook_core_stays_harness_neutral():
    """CC 专有的几块不许混进共用核心，否则 Codex 入口会连 CC 的假设一起继承。

    只扫代码，不扫模块 docstring：文件头**必须**点名这几个符号，说明它们是被刻意留在
    各自入口里的。把说明文字也算作违规，等于逼着后人删掉唯一写着理由的那段话。
    """
    source =(HOOKS_DIR / "hook_core.py").read_text(encoding="utf-8")
    module_doc = ast.get_docstring(ast.parse(source), clean=False)
    code = source.replace(module_doc, "", 1) if module_doc else source
    for name in ("_INERT_TOOLS", "_is_inert", "_resolve_cc_team_name", "_yield_if_superseded"):
        assert name not in code, f"{name} 是宿主专有的，不该出现在 hook_core.py 的代码里"


def test_hook_core_copies_are_byte_identical():
    """与仓内所有 hook 同规矩：两份副本逐字节一致（I1 也会再钉一次）。"""
    plugin_copy = (HOOKS_DIR / "hook_core.py").read_bytes()
    src_copy = (ROOT / "src" / "aiteam" / "hooks" / "hook_core.py").read_bytes()
    assert plugin_copy == src_copy
