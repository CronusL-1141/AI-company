"""工具分组开关 + 只读档单测（工具渐进式加载 P2）。

覆盖：AITEAM_TOOLSETS 解析（all/default/列表/未知组名警告/混用增量）、
default 组 ≤50 硬顶、AITEAM_READONLY 剔除写工具且保留读工具、缺省全量 127。
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from fastmcp import FastMCP

from aiteam.mcp.tools import register_all
from aiteam.mcp.tools.toolsets import (
    ALL_TOOLSETS,
    DEFAULT_TOOLSETS,
    DESTRUCTIVE_TOOLS,
    WRITE_TOOLS,
    resolve_readonly,
    resolve_toolsets,
)
from aiteam.services.tool_call_text import CC_TOOL_PREFIXES

# 全量工具数基线——改动此数须同步 docs/CHANGELOG（红线 I6 只认工具计数）。
TOTAL_TOOLS = 127
DEFAULT_HARD_CAP = 50


def _registered_names(monkeypatch, env: dict[str, str] | None = None) -> list[str]:
    """在给定 env 下注册全部模块，返回裸工具名列表。

    走公开的 ``list_tools()``，不读私有组件表——私有面是 fastmcp 4.0 的必炸点，
    测试替身先于生产代码撞上去没有意义。
    """
    monkeypatch.delenv("AITEAM_TOOLSETS", raising=False)
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    for key, val in (env or {}).items():
        monkeypatch.setenv(key, val)
    mcp = FastMCP(name="test")
    register_all(mcp)
    return sorted(tool.name for tool in asyncio.run(mcp.list_tools()))


# ---------------------------------------------------------------------------
# resolve_toolsets：纯函数解析
# ---------------------------------------------------------------------------


def test_resolve_none_is_all() -> None:
    assert resolve_toolsets(None) == set(ALL_TOOLSETS)


def test_resolve_empty_string_is_all() -> None:
    assert resolve_toolsets("") == set(ALL_TOOLSETS)


def test_resolve_all_keyword() -> None:
    assert resolve_toolsets("all") == set(ALL_TOOLSETS)
    assert resolve_toolsets("ALL") == set(ALL_TOOLSETS)


def test_resolve_default_keyword() -> None:
    assert resolve_toolsets("default") == set(DEFAULT_TOOLSETS)


def test_resolve_explicit_list() -> None:
    assert resolve_toolsets("task,team") == {"task", "team"}


def test_resolve_list_trims_and_lowercases() -> None:
    assert resolve_toolsets(" Task , TEAM ") == {"task", "team"}


def test_resolve_unknown_name_warns_and_ignored(capsys: pytest.CaptureFixture) -> None:
    result = resolve_toolsets("task,bogus")
    assert result == {"task"}
    err = capsys.readouterr().err
    assert "bogus" in err


def test_resolve_incremental_default_plus_group() -> None:
    # default + 增量组
    result = resolve_toolsets("default,ecosystem")
    assert result == set(DEFAULT_TOOLSETS) | {"ecosystem"}


def test_resolve_all_unknown_falls_back_to_all(
    capsys: pytest.CaptureFixture,
) -> None:
    result = resolve_toolsets("zzz,qqq")
    assert result == set(ALL_TOOLSETS)
    assert "回退" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# resolve_readonly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", " On "])
def test_resolve_readonly_truthy(raw: str) -> None:
    assert resolve_readonly(raw) is True


@pytest.mark.parametrize("raw", [None, "", "0", "false", "no", "off", "random"])
def test_resolve_readonly_falsy(raw) -> None:
    assert resolve_readonly(raw) is False


# ---------------------------------------------------------------------------
# 注册期行为
# ---------------------------------------------------------------------------


def test_default_env_registers_full_total(monkeypatch: pytest.MonkeyPatch) -> None:
    """无任何 env → 全量工具注册（TOTAL_TOOLS），向后兼容不变。"""
    names = _registered_names(monkeypatch)
    assert len(names) == TOTAL_TOOLS


def test_channel_read_tools_available_in_readonly_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "channels", "AITEAM_READONLY": "1"})
    assert "channel_wait" not in names
    assert {"channel_read", "channel_unread", "channel_who"} <= set(names)
    assert "channel_send" not in names
    assert "channel_read_ack" not in names
    assert "channel_identity" not in names


def test_session_launch_requires_writable_channel_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "session_launch" in _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "channels"})
    assert "session_launch" not in _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "default"})
    assert "session_launch" not in _registered_names(
        monkeypatch, {"AITEAM_TOOLSETS": "channels", "AITEAM_READONLY": "1"}
    )


def test_toolsets_all_registers_full_total(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "all"})
    assert len(names) == TOTAL_TOOLS


def test_default_group_under_hard_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """default 组注册后工具数硬顶 ≤50（普适护栏 + 官方 30-50 拐点）。"""
    names = _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "default"})
    assert len(names) <= DEFAULT_HARD_CAP
    # 核心组代表工具必须在
    assert "task_create" in names
    assert "task_memo_add" in names
    assert "memory_search" in names


def test_explicit_group_only_registers_that_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "task"})
    assert all(n.startswith("task") for n in names)
    # ecosystem 组不该出现
    assert not any(n.startswith("ecosystem_") for n in names)


def test_incremental_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _registered_names(monkeypatch, {"AITEAM_TOOLSETS": "default"})
    inc = _registered_names(
        monkeypatch, {"AITEAM_TOOLSETS": "default,ecosystem"}
    )
    assert len(inc) > len(base)
    assert any(n.startswith("ecosystem_") for n in inc)


# ---------------------------------------------------------------------------
# 只读档
# ---------------------------------------------------------------------------


def test_readonly_removes_write_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """全量 + 只读 → 写工具全部剔除，读工具全部保留。"""
    full = set(_registered_names(monkeypatch))
    ro = set(_registered_names(monkeypatch, {"AITEAM_READONLY": "1"}))
    # 剔除量 == 全量里命中 WRITE_TOOLS 的数量
    assert full - ro == (full & WRITE_TOOLS)
    # 写工具一个不剩
    assert not (ro & WRITE_TOOLS)
    # 代表性写工具确实没了
    for w in ("task_create", "task_create_batch", "task_update", "report_save", "os_restart_api"):
        assert w not in ro
    # 代表性读工具仍在
    for r in ("task_list_project", "task_memo_read", "task_status", "team_list", "usage_reconciliation"):
        assert r in ro


def test_readonly_orthogonal_to_toolsets(monkeypatch: pytest.MonkeyPatch) -> None:
    """只读与分组正交叠加：default + 只读。"""
    ro = set(
        _registered_names(
            monkeypatch,
            {"AITEAM_TOOLSETS": "default", "AITEAM_READONLY": "1"},
        )
    )
    assert "task_create" not in ro  # 写，剔除
    assert "task_memo_add" not in ro  # 写，剔除
    assert "task_memo_read" in ro  # 读，保留
    assert not (ro & WRITE_TOOLS)


@pytest.mark.parametrize("isolate_http_threads", [False, True], ids=["stdio", "http"])
def test_every_tool_declares_read_or_write_as_write_tools_says(
    monkeypatch: pytest.MonkeyPatch, isolate_http_threads: bool,
) -> None:
    """tools/list carries readOnlyHint for every tool, equal to "not in WRITE_TOOLS".

    Write tools also say destructiveHint explicitly: the spec defaults it to true, so
    leaving it out would mark every write tool destructive. Both registration paths.
    """
    monkeypatch.delenv("AITEAM_TOOLSETS", raising=False)
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    mcp = FastMCP(name="test")
    register_all(mcp, isolate_http_threads=isolate_http_threads)
    tools = asyncio.run(mcp.list_tools())
    assert len(tools) == TOTAL_TOOLS
    wrong = {}
    for tool in tools:
        hints = tool.to_mcp_tool().annotations  # exactly what tools/list sends
        written = tool.name in WRITE_TOOLS
        expected = (not written, (tool.name in DESTRUCTIVE_TOOLS) if written else None)
        actual = (hints.readOnlyHint, hints.destructiveHint) if hints else None
        if actual != expected:
            wrong[tool.name] = {"expected": expected, "actual": actual}
    assert not wrong, wrong


# Written out here, independently of toolsets.py: a tool joins or leaves the
# destructive list only by changing both. Routine work-state updates are not here:
# task_update is how every agent records progress, and Codex asks for approval on
# each destructive call, so marking it would put every task update behind a prompt.
# memory_add / task_memo_add append (supersedes marks the old entry invalid, keeping it).
EXPECTED_DESTRUCTIVE = {
    "project_delete", "memory_invalidate", "memory_reconcile_apply", "os_restart_api",
    "os_config_change", "feedback_account", "ecosystem_tag_apply_batch", "model_config_set",
}


def test_destructive_tools_are_the_expected_write_tools() -> None:
    assert DESTRUCTIVE_TOOLS == EXPECTED_DESTRUCTIVE
    assert DESTRUCTIVE_TOOLS <= WRITE_TOOLS, DESTRUCTIVE_TOOLS - WRITE_TOOLS
    assert not {"memory_add", "task_memo_add"} & DESTRUCTIVE_TOOLS


def test_write_tools_all_exist_in_full_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WRITE_TOOLS 清单不得含幽灵名（防工具改名后清单失效）。"""
    full = set(_registered_names(monkeypatch))
    ghosts = WRITE_TOOLS - full
    assert not ghosts, f"WRITE_TOOLS 含已不存在的工具：{ghosts}"


_PLUGIN = Path(__file__).resolve().parents[2] / "plugin"


def test_both_installs_tool_names_are_known() -> None:
    """Claude Code names an MCP tool after its server, and one a plugin brings after the plugin and its server."""
    [server] = json.loads((_PLUGIN / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    plugin = json.loads((_PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["name"]
    assert CC_TOOL_PREFIXES == (f"mcp__{server}__", f"mcp__plugin_{plugin}_{server}__")


def test_agent_templates_deny_live_tools_under_both_installs_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """plugin/agents/*.md 的 disallowedTools：工具都还在，而且两种安装下的全名都写了。

    宿主按全名比对，对不认识的名字不报错：退役的工具会一直挂着没人发现（2026-07-27 批 8a
    实测：5 个模板全都还在拒 git_auto_commit / git_create_pr）；插件带来的服务器，工具名另有
    前缀，只写源码安装的名字时，插件用户派出的子 agent 照样能调 project_delete（任务 d17be1ec）。
    """
    live = set(_registered_names(monkeypatch))
    denied = 0
    for template in sorted((_PLUGIN / "agents").glob("*.md")):
        by_source, by_plugin = (
            set(re.findall(rf"^\s*- {re.escape(prefix)}([\w-]+)$", template.read_text(encoding="utf-8"), re.M))
            for prefix in CC_TOOL_PREFIXES)
        assert by_source == by_plugin, f"{template.name}: 两种安装下的名字不成对"
        assert by_source <= live, f"{template.name}: 含已不存在的工具"
        denied += bool(by_source)
    assert denied


# A write call: a literal non-GET verb as the first argument (_api_call("POST", ...),
# _write_call("PUT", ...)) or as a Request's method.
_MUTATING_CALL = re.compile(r'\(\s*"(POST|PUT|PATCH|DELETE)"|method\s*=\s*"(POST|PUT|PATCH|DELETE)"')


def _mutating_verbs_by_tool() -> dict[str, set[str]]:
    """扫 tools/*.py：每个 @mcp.tool 函数经本模块辅助函数（任意深度）发出的非 GET 动词。

    只看工具函数体会漏掉经辅助函数写库的工具：ecosystem_summary_* 默认经
    _auto_save_report 发 POST /api/reports，曾因此被标成只读。
    """
    import ast
    from pathlib import Path

    tools_dir = Path(__file__).resolve().parents[2] / "src" / "aiteam" / "mcp" / "tools"
    verbs: dict[str, set[str]] = {}
    for path in sorted(tools_dir.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        functions: dict[str, list[ast.AST]] = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, []).append(node)

        def reached(name: str, seen: frozenset[str]) -> set[str]:
            found: set[str] = set()
            for node in functions[name]:
                found |= {a or b for a, b in _MUTATING_CALL.findall(ast.get_source_segment(source, node) or "")}
                for call in ast.walk(node):
                    callee = call.func.id if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) else ""
                    if callee in functions and callee not in seen:
                        found |= reached(callee, seen | {callee})
            return found

        for name, nodes in functions.items():
            is_tool = any(
                (isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool")
                or getattr(d, "attr", "") == "tool"
                for node in nodes for d in node.decorator_list
            )
            if is_tool and (found := reached(name, frozenset({name}))):
                verbs[name] = found
    return verbs


def test_every_mutating_tool_is_classified_as_write() -> None:
    """走 POST/PUT/PATCH/DELETE 的工具一律进 WRITE_TOOLS，不设「只回结果」豁免。

    diagnose_task_failure 曾以「POST 却只回诊断」留在读侧，而诊断每次都落一条
    task.failure_diagnosed 事件——AITEAM_READONLY 档下照样写库。
    """
    verbs = _mutating_verbs_by_tool()
    assert "diagnose_task_failure" in verbs  # 扫描器本身得看得见这类工具
    assert "ecosystem_summary_weekly" in verbs  # 经辅助函数写库的也看得见
    unclassified = {name: sorted(v) for name, v in verbs.items() if name not in WRITE_TOOLS}
    assert not unclassified, f"写动词工具未进 WRITE_TOOLS：{unclassified}"


def test_readonly_drops_diagnose_task_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """诊断会落事件，只读档不得注册它。"""
    ro = set(_registered_names(monkeypatch, {"AITEAM_READONLY": "1"}))
    assert "diagnose_task_failure" not in ro


# Their defaults save the generated markdown as a report. Required arguments only.
SUMMARY_TOOL_CALLS = {
    "ecosystem_summary_weekly": {},
    "ecosystem_summary_by_tag": {"tag": "mcp"},
    "ecosystem_summary_top_n": {},
    "ecosystem_summary_health": {},
}


def test_summary_tools_write_a_report_by_default_and_say_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checked by behaviour, apart from the source scan: each default call sends POST /api/reports."""
    import aiteam.mcp.tools.ecosystem as ecosystem_tools

    requests: list[tuple[str, str]] = []

    def api(method, path, data=None, extra_headers=None):
        requests.append((method, path.split("?", 1)[0]))
        if (method, path) == ("POST", "/api/reports"):  # ReportDetail, as the route answers
            return {"id": "r-1", "filename": "a_t_d.md", "author": data["author"], "topic": data["topic"],
                    "report_type": data["report_type"], "date": "2026-12-06", "size_bytes": 1,
                    "project_id": "", "task_id": "", "team_id": "", "content": data["content"]}
        return {"markdown": "# 摘要", "generated_at": "2026-12-06T00:00:00Z"}

    monkeypatch.setattr(ecosystem_tools, "_api_call", api)
    monkeypatch.delenv("AITEAM_TOOLSETS", raising=False)
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    mcp = FastMCP(name="test")
    register_all(mcp, isolate_http_threads=True)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    for name, arguments in SUMMARY_TOOL_CALLS.items():
        assert tools[name].to_mcp_tool().annotations.readOnlyHint is False, name
        requests.clear()
        asyncio.run(mcp.call_tool(name, arguments))
        assert ("POST", "/api/reports") in requests, (name, requests)


def test_reconcile_candidates_is_a_write_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A default call claims or renews the 30-minute reconcile lease and blocks other sessions.

    The read-only profile also drops memory_reconcile_apply, the only call that gives
    the lease back, so a read-only session would hold it until it runs out.
    """
    assert "memory_reconcile_candidates" not in set(_registered_names(monkeypatch, {"AITEAM_READONLY": "1"}))
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    mcp = FastMCP(name="test")
    register_all(mcp, isolate_http_threads=True)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert tools["memory_reconcile_candidates"].to_mcp_tool().annotations.readOnlyHint is False
