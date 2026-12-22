"""The baseline measurement sections (scripts/arch_baseline) count what the report counts.

Every input is built here: a temporary database, session records, a run history
and rollups. Nothing reads the machine's real data, starts the API or spawns hooks
(the hook benchmark has its own file).
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import sqlite3
from argparse import Namespace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
# Loading the command line registers the folder as the arch_baseline package.
_spec = importlib.util.spec_from_file_location("arch_baseline_cli", ROOT / "scripts" / "arch_baseline" / "__main__.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

from arch_baseline import (  # noqa: E402 - registered by loading the command line above
    code_ledger,
    common,
    cpu,
    db_size,
    db_usage,
    hook_registry,
    procs,
    routes,
    summary,
    testlock_history,
    transcripts,
)

WINDOW = common.Window.ending(date(2026, 12, 21), 30)


def at(days: float, window: common.Window = WINDOW) -> datetime:
    """A moment ``days`` after the window starts (negative: before it)."""
    return window.start + timedelta(days=days)


def stored(moment: datetime) -> str:
    """The database's text form of a moment (UTC)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def iso(moment: datetime) -> str:
    """The session records' form of a moment."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


SCHEMA = """
CREATE TABLE events (id INTEGER PRIMARY KEY, type TEXT, data TEXT, timestamp TEXT);
CREATE INDEX ix_events_type ON events(type);
CREATE TABLE agent_activities (id INTEGER PRIMARY KEY, session_id TEXT, tool_name TEXT, timestamp TEXT);
CREATE TABLE codex_usage_observations (observation_id TEXT, saved_at TEXT, payload TEXT, kind TEXT);
CREATE TABLE codex_usage_source_cursors (source_id TEXT, revision INTEGER);
CREATE TABLE channel_wake_deliveries (target_harness TEXT, codex_route TEXT, stage TEXT, reason TEXT, decided_at TEXT);
CREATE TABLE session_launches (id TEXT);
CREATE TABLE codex_exec_launches (launch_id TEXT, state TEXT, started_at TEXT);
CREATE TABLE wake_sessions (id TEXT);
CREATE TABLE notices (key TEXT, catalog_id TEXT, first_seen_at TEXT);
CREATE TABLE notice_deliveries (host TEXT, event TEXT, claimed_at TEXT, lost_at TEXT);
"""

CC = "4a5b6c7d-1111-4222-8333-444455556666"
CODEX = "019b2c3d-1111-7222-8333-444455556666"


def rollup(bucket: str, counts: dict, pid: int = 1, **extra) -> dict:
    return {
        "bucket": bucket,
        "counts": counts,
        "total": sum(counts.values()),
        "pid": pid,
        "process_started_at": "2026-12-01T00:00:00",
        **extra,
    }


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "os.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    inside, before, last_day = stored(at(5)), stored(at(-3)), stored(at(29.5))
    conn.executemany(
        "INSERT INTO events (type, data, timestamp) VALUES (?, ?, ?)",
        [
            ("cc.tool_use", "{}", inside),
            ("cc.tool_complete", "{}", inside),
            ("agent.updated", "{}", before),
            (
                "api.request_rollup",
                json.dumps(
                    rollup(
                        "2026-12-01T10",
                        {"POST /api/hooks/event|hook-or-mcp": 30, "GET /api/teams/{team_id}/status|dashboard": 5},
                        hook_ingest={"slow": 2},
                    )
                ),
                inside,
            ),
            (
                "api.request_rollup",
                json.dumps(rollup("2026-12-01T10", {"POST /api/hooks/event|hook-or-mcp": 10,
                                                    "POST /api/hooks/cc|unknown": 8}, pid=2, final=True)),
                inside,
            ),
            ("api.request_rollup", json.dumps(rollup("2026-12-01T11", {"GET /api/gone|dashboard": 1})), inside),
            ("api.request_rollup", json.dumps(rollup("2026-10-01T11", {"GET /api/old|dashboard": 9})), before),
        ],
    )
    conn.executemany(
        "INSERT INTO agent_activities (session_id, tool_name, timestamp) VALUES (?, ?, ?)",
        [
            (CC, "mcp__ai-team-os__task_status", inside),
            (CC, "Bash", inside),
            (CODEX, "mcp__ai_team_os__task_status", last_day),
            (CODEX, "mcp__ai_team_os__task_status", last_day),
            # "_" in LIKE would match this; startswith does not.
            (CODEX, "mcp__aiXteamXos__task_status", inside),
            (CC, "mcp__ai-team-os__task_status", before),
        ],
    )
    conn.executemany(
        "INSERT INTO codex_usage_observations VALUES (?, ?, ?, ?)",
        [("a", inside, "x" * 100, "legacy"), ("b", inside, "x" * 100, "ledger"), ("c", before, "x", "ledger")],
    )
    conn.execute("INSERT INTO codex_usage_source_cursors VALUES ('s', 42)")
    conn.executemany(
        "INSERT INTO channel_wake_deliveries VALUES (?, ?, ?, ?, ?)",
        [
            ("codex", "queue_only", "delivered", None, inside),
            ("codex", "queue_only", "skipped", "busy", inside),
            (None, None, "skipped", "no_holder", inside),
        ],
    )
    conn.execute("INSERT INTO codex_exec_launches VALUES ('l', 'unbound', ?)", (inside,))
    conn.executemany("INSERT INTO notices VALUES (?, ?, ?)", [("k1", "api_down", inside), ("k2", "api_down", before)])
    conn.execute("INSERT INTO notice_deliveries VALUES ('codex', 'UserPromptSubmit', ?, ?)", (inside, inside))
    conn.commit()
    conn.close()
    return path


def test_window_is_whole_local_days_in_the_database_text_form():
    assert WINDOW.start.hour == WINDOW.end.hour == 0
    assert WINDOW.end.date() == date(2026, 12, 21)
    assert 29.9 < WINDOW.days < 30.1
    # Comparable with stored timestamps: same layout, UTC.
    assert WINDOW.start_utc < stored(at(0.001)) < WINDOW.end_utc
    assert WINDOW.start_utc == WINDOW.start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def test_tables_escape_pipes_and_numbers_read_as_in_the_report():
    table = common.md_table(["a", "b"], [["x|y", None]])
    assert table.splitlines()[2] == "| x\\|y |  |"
    assert common.num(1234567) == "1,234,567"
    assert common.pct(1, 3) == "33.3%"
    assert common.pct(1, 0) == "—"
    assert common.quantile([1, 2, 3, 4], 0.5) == pytest.approx(2.5)


def test_script_names_come_from_a_split_not_a_backtracking_search():
    assert (
        common.script_name('"py" "${CLAUDE_CONFIG_DIR:-$HOME/x}/hooks/ai-team-os/send_event.py" Stop')
        == "send_event.py"
    )
    assert common.script_name("'/x/hooks/guard.sh'") == "guard.sh"
    assert common.script_name("python -c pass") is None
    # An inline script of one long word: a "<name>.py" regex search went quadratic on these
    # (82 s on one real session record); the split stays linear.
    assert common.script_name("bash -c " + "x" * 200_000 + " run.py") == "run.py"


def test_database_is_opened_read_only(db):
    conn = common.open_ro(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM events")


def test_process_lines_parse_and_split_production_from_other_apis(tmp_path):
    output = "\n".join(
        [
            "  101     1  400000   1-02:03:04   2-00:00:00 /usr/bin/python3 -m aiteam.runtime.serve --port 8000",
            "  102   101  120000     00:01.50     01:00:00 python -m aiteam.mcp.server",
            "  103     1  180000     00:03.00     10:00:00 python -m uvicorn aiteam.api.app:create_app --factory",
            "  104     1   10000     00:00.01     00:10    /usr/bin/vim notes.txt",
        ]
    )
    found = procs.parse_ps(output)
    assert [p.pid for p in found] == [101, 102, 103]
    assert found[0].cpu_s == 86400 + 2 * 3600 + 3 * 60 + 4
    assert found[1].elapsed_s == 3600
    production = tmp_path / "aiteam.db"
    found[0].databases = [str(production)]
    found[2].databases = [str(tmp_path / "garbage" / "aiteam.db")]
    assert [procs.classify(p, production) for p in found] == [procs.KIND_API, procs.KIND_MCP, procs.KIND_OTHER_API]
    assert procs.parse_footprint("phys_footprint: 471 MB\nphys_footprint_peak: 1175 MB\n") == (471.0, 1175.0)
    assert procs.parse_footprint("phys_footprint: 512 KB\n") == (0.5, None)


def test_hook_registrations_count_always_and_conditional_handlers():
    document = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": '"python3" "/cfg/hooks/ai-team-os/send_event.py" PreToolUse',
                        }
                    ],
                },
                {
                    "matcher": "Agent|Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "timeout": 5,
                            "command": "python3 '/x/hooks/ai-team-os/workflow_reminder.py' PreToolUse",
                        }
                    ],
                },
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "'/x/hooks/guard.sh'"}]},
            ],
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "python3 /x/hooks/ai-team-os/channel_unread.py leader-cc"}]}
            ],
        }
    }
    rows = hook_registry.handlers(document)
    assert [(r["script"], r["argument"], r["os"]) for r in rows] == [
        ("send_event", "", True),
        ("workflow_reminder", "", True),
        ("guard", "", False),
        ("channel_unread", "leader-cc", True),
    ]
    events = {e["event"]: e for e in hook_registry.per_event(rows)}
    assert (events["PreToolUse"]["low"], events["PreToolUse"]["high"]) == (1, 2)
    assert (events["UserPromptSubmit"]["low"], events["UserPromptSubmit"]["high"]) == (1, 1)
    assert [r["script"] for r in events["PreToolUse"]["other"]] == ["guard"]


def test_database_section_folds_indexes_into_tables_and_counts_the_window(db):
    args = Namespace(db=str(db))
    result = db_size.collect(args, WINDOW)
    events = result["followed"]["events"]
    assert events["rows"] == 7 and events["window_rows"] == 5
    assert "ix_events_type" in events["indexes"]
    assert result["tables"]["events"] >= events["indexes"]["ix_events_type"]
    assert result["followed"]["codex_usage_source_cursors"]["max_revision"] == 42
    assert dict((k, n) for k, n, *_ in result["observation_kinds"]) == {"legacy": 1, "ledger": 2}
    assert dict(result["event_types"])["api.request_rollup"] == 3
    assert result["followed"]["events"]["readers"] == {"GET /api/events.*": 0}
    by_route = {"GET /api/teams/{team_id}/activities": 2, "GET /api/agents/{agent_id}/activities": 3, "GET /api/x": 9}
    assert routes.pattern_counts(by_route, [r"GET /api/.+/activities"]) == {r"GET /api/.+/activities": 5}
    text = db_size.render(result)
    assert "| 表 | 体量（表加索引） | 行数 | 每行 | 30 天新增行 | 近 7 天每天 | 存的是什么 | 读 |" in text


def test_usage_section_splits_hosts_by_prefix_and_session_version(db, tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "notice-local.cc.jsonl").write_text(
        json.dumps({"catalog_id": "release_available"}) + "\nnot json\n", encoding="utf-8"
    )
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    result = db_usage.collect(Namespace(db=str(db)), WINDOW)
    tools = result["tools"]
    assert tools["cc"] == {"task_status": 1}
    assert tools["codex"] == {"task_status": 2}
    assert result["hosts"]["cc"] == {"calls": 2, "sessions": 1}
    assert result["hosts"]["codex"] == {"calls": 3, "sessions": 1}
    assert result["hourly"]["hours"] == 2
    assert result["notices"] == {"api_down": 1}
    assert "api_down" not in result["never_seen"]
    assert result["local_notices"] == {"release_available": 1}
    assert result["deliveries"] == [["codex", "UserPromptSubmit", 1, 1]]
    assert result["launches"]["codex_exec_launches"] == {"unbound": 1}
    text = db_usage.render(result)
    assert "| 宿主 / codex_route | 窗口内 | 阶段 |" in text
    assert "release_available" not in text.split("从未出现")[-1]


def test_tool_usage_reports_zero_calls_per_module():
    declared = {"task_status": "task", "task_list": "task", "meeting_create": "meeting"}
    usage = db_usage.tool_usage([("mcp__ai-team-os__task_status", 3), ("mcp__ai_team_os__channel_wait", 2)], declared)
    assert usage["zero"] == 2
    assert usage["zero_by_module"] == {"task": [1, 2], "meeting": [1, 1]}
    assert usage["undeclared_called"] == ["channel_wait"]
    # Shares count declared tools only: the retired channel_wait is listed apart.
    assert (usage["declared_calls"], usage["top10_calls"]) == (3, 3)


def test_declared_tools_are_read_from_this_tree():
    tools = db_usage.declared_tools(ROOT)
    assert tools.get("task_memo_add") == "task"
    assert len(tools) > 50


def _cc_line(moment, **fields) -> str:
    return json.dumps({"timestamp": iso(moment), **fields}, separators=(",", ":"))


def _tool(moment, tool_id, name, **fields) -> str:
    return _cc_line(
        moment, type="assistant", message={"content": [{"type": "tool_use", "id": tool_id, "name": name}]}, **fields
    )


def test_transcript_scan_deduplicates_and_counts_timeouts(tmp_path):
    os_cmd = '"python3" "/cfg/hooks/ai-team-os/{}"'
    project = tmp_path / "cc" / "projects" / "p"
    (project / "s1" / "subagents").mkdir(parents=True)
    inside = at(3)
    (project / "s1.jsonl").write_text(
        "\n".join(
            [
                _tool(inside, "t1", "Bash"),
                _tool(inside, "t2", "Read"),
                _tool(at(-2), "t-old", "Bash"),
                _cc_line(inside, type="user", promptId="p1", isSidechain=False),
                _cc_line(inside, type="user", promptId="p1", isSidechain=False),
                _cc_line(
                    inside,
                    type="system",
                    subtype="stop_hook_summary",
                    uuid="s1",
                    hookInfos=[
                        {"command": os_cmd.format("send_event.py") + " Stop", "durationMs": 6000},
                        {"command": os_cmd.format("turn_end_guard.py"), "durationMs": 10},
                    ],
                ),
                _cc_line(
                    inside,
                    type="attachment",
                    uuid="a1",
                    attachment={
                        "type": "hook_cancelled",
                        "hookEvent": "PreToolUse",
                        "command": os_cmd.format("send_event.py"),
                        "durationMs": 5001,
                        "timedOut": True,
                    },
                ),
                _cc_line(
                    inside,
                    type="attachment",
                    uuid="a1",
                    attachment={
                        "type": "hook_cancelled",
                        "hookEvent": "PreToolUse",
                        "command": os_cmd.format("send_event.py"),
                        "durationMs": 5001,
                        "timedOut": True,
                    },
                ),
                _cc_line(
                    inside,
                    type="attachment",
                    uuid="a2",
                    attachment={"type": "hook_cancelled", "hookEvent": "PostToolUse"},
                ),
                _cc_line(inside, type="system", subtype="compact_boundary", uuid="c1"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # The same tool call seen again in a subagent record counts once, as a subagent call.
    (project / "s1" / "subagents" / "agent-1.jsonl").write_text(
        _tool(inside, "t1", "Bash", isSidechain=True)
        + "\n"
        + _tool(inside, "t3", "mcp__ai-team-os__report_save")
        + "\n",
        encoding="utf-8",
    )
    rollout = tmp_path / "codex" / "sessions" / "2026" / "12" / "01"
    rollout.mkdir(parents=True)
    call = json.dumps(
        {
            "timestamp": iso(inside),
            "type": "response_item",
            "payload": {"type": "function_call", "call_id": "c-1", "name": "exec"},
        },
        # Rollouts are compact JSON lines, the way Codex writes them.
        separators=(",", ":"),
    )
    (rollout / "r.jsonl").write_text(call + "\n" + call + "\n", encoding="utf-8")
    args = Namespace(cc_config_dirs=[str(tmp_path / "cc")], codex_homes=[str(tmp_path / "codex")])
    result = transcripts.collect(args, WINDOW)
    cc = result["cc"]
    assert cc["tool_calls"] == 3 and cc["subagent_tool_calls"] == 2
    assert cc["workflow_reminder_calls"] == 1
    assert cc["prompts"] == 1 and cc["stops"] == 1 and cc["compacts"] == 1
    assert cc["stop_send_event"]["n"] == 1 and cc["stop_send_event"]["over_timeout"] == 1
    assert cc["stop_os_processes"] == {"send_event.py": 1, "turn_end_guard.py": 1}
    assert cc["timeouts"] == {"PreToolUse send_event.py": 1} and cc["os_timeouts"] == 1
    assert cc["cancelled_without_timeout"] == {"PostToolUse": 1}
    assert (cc["files"], cc["subagent_files"], cc["main_files"]) == (2, 1, 1)
    assert result["codex_rollouts"] == {"calls": 1, "sessions": 1, "names": {"exec": 1}}
    processes = dict(transcripts.cc_processes(cc))
    assert processes["CC PreToolUse workflow_reminder"] == 1
    assert processes["CC PostToolUse deep_review_link"] == 1
    assert processes["CC Stop"] == 2
    assert "| hook | 超时数 | 分母 | 超时率 |" in transcripts.render(result)


def test_rollups_sum_one_hour_across_processes(db, tmp_path, monkeypatch):
    ledger = tmp_path / "data" / "hook-delivery"
    ledger.mkdir(parents=True)
    moment = at(4).astimezone(UTC).isoformat()
    (ledger / "ledger.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"t": moment, "cls": "timeout_after_send"},
                {"t": moment, "replay": "duplicate"},
                {"t": at(-1).astimezone(UTC).isoformat(), "cls": "refused"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "data"))
    result = routes.collect(Namespace(db=str(db)), WINDOW)
    roll = result["rollups"]
    assert roll["rows"] == 3 and roll["buckets"] == 2 and roll["processes"] == 2 and roll["finals"] == 1
    assert roll["by_route"]["POST /api/hooks/event"] == 40
    assert roll["peaks"]["POST /api/hooks/event"] == ("2026-12-01T10", 40, 1)
    # Both entries are one figure. Hours count every bucket some process rolled up, hooks or not.
    assert roll["hooks"] == {"requests": 48, "median": 24, "p90": pytest.approx(43.2), "peak": ("2026-12-01T10", 48)}
    assert roll["hook_ingest"] == {"slow": 2}
    assert result["delivery"] == {"classes": {"timeout_after_send": 1}, "replays": {"duplicate": 1}}
    text = routes.render(result)
    assert "| 路由 | 次数 | 占比 | 峰值小时（UTC 桶） | 峰值次数 | 有请求的小时 |" in text
    assert "hook POST 48 次（`POST /api/hooks/event` 40、`POST /api/hooks/cc` 8）" in text
    # Only the scripts keep a delivery ledger, so its share is of their posts.
    assert "占 `POST /api/hooks/event` 的比例）：timeout_after_send 1（2.50%）" in text


def test_declared_routes_apply_prefixes_and_match_requests(tmp_path):
    api = tmp_path / "src" / "aiteam" / "api" / "routes"
    api.mkdir(parents=True)
    (api / "tasks.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/api/tasks')\n"
        "@router.get('/{task_id}')\nasync def get(task_id): ...\n"
        "@router.post('')\nasync def create(): ...\n"
        "@router.websocket('/ws')\nasync def ws(): ...\n",
        encoding="utf-8",
    )
    (api.parent / "app.py").write_text(
        "@app.api_route('/mcp', methods=['GET', 'PUT'])\nasync def mcp(): ...\n", encoding="utf-8"
    )
    declared = routes.declared_routes(tmp_path)
    assert sorted((d["method"], d["path"]) for d in declared) == [
        ("GET", "/api/tasks/{task_id}"),
        ("GET", "/mcp"),
        ("POST", "/api/tasks"),
        ("PUT", "/mcp"),
        ("WS", "/api/tasks/ws"),
    ]
    zero, gone = routes.zero_request(declared, {"GET /api/tasks/{id}": 3, "GET /mcp/": 1, "GET /api/removed": 2})
    assert sorted((z["method"], z["path"]) for z in zero) == [
        ("POST", "/api/tasks"),
        ("PUT", "/mcp"),
        ("WS", "/api/tasks/ws"),
    ]
    assert gone == ["GET /api/removed"]


@pytest.mark.parametrize(
    ("path", "mechanism"),
    [
        ("src/aiteam/hooks/send_event.py", "hook 客户端脚本"),
        ("src/aiteam/api/hook_translator.py", "hook 服务端入库"),
        ("scripts/check_invariants.sh", "机检与发版脚本"),
        ("src/aiteam/storage/repository.py", "存储核心（repository、models、types…）"),
        ("dashboard/src/pages/Home.tsx", "Dashboard 其他"),
        ("tests/unit/test_codex_wake_queue.py", "唤醒与会话拉起"),
        # Every path under src/aiteam contains "team": the core rule takes what no earlier rule did.
        ("src/aiteam/oddity.py", "任务、团队、agent 核心"),
        ("scripts/oddity.py", code_ledger.OTHER),
    ],
)
def test_code_rules_match_in_order(path, mechanism):
    assert code_ledger.mechanism_of(path) == mechanism


def test_code_areas_and_import_votes():
    assert code_ledger.area_of("tests/unit/x.py") == "测试"
    assert code_ledger.area_of("dashboard/src/a.test.tsx") == "测试"
    assert code_ledger.area_of("plugin/hooks/send_event.py") == "plugin"
    assert code_ledger.area_of("install.py") == "src"
    text = "from aiteam.storage import repository\nimport aiteam.storage.models\nfrom aiteam.hooks import send_event\n"
    mapping = {"storage": "存储核心", "storage.models": "存储核心", "hooks": "hook 客户端脚本"}
    assert code_ledger.vote(text, lambda module: mapping.get(module, code_ledger.OTHER)) == "存储核心"
    assert code_ledger.vote("import os\n", lambda module: "x") == code_ledger.OTHER


def test_hook_copies_count_identical_same_named_files(tmp_path, monkeypatch):
    for folder, files in {
        "src/aiteam/hooks": {"core.py": "a\nb\n", "only.py": "x\n"},
        "plugin/hooks": {"core.py": "a\nb\n"},
        "plugin/harness/codex/hooks": {"core.py": "changed\n"},
    }.items():
        (tmp_path / folder).mkdir(parents=True)
        for name, text in files.items():
            (tmp_path / folder / name).write_text(text, encoding="utf-8")
    copies = code_ledger.hook_copies(tmp_path)
    assert copies["folders"]["src/aiteam/hooks"] == {"files": 2, "lines": 3}
    assert copies["identical_names"] == 1
    assert copies["redundant_lines"] == 2


def _run(epoch: float, run_id: str, **fields) -> dict:
    stamp = datetime.fromtimestamp(epoch).astimezone()
    return {
        "type": "run",
        "ts": stamp.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "epoch": epoch,
        "run_id": run_id,
        "project": "os",
        "kind": "pytest",
        "lane": "targeted",
        "wall_s": 10.0,
        "cpu_s": 36.0,
        **fields,
    }


def test_history_filters_project_window_and_duplicates(tmp_path):
    inside, before = at(10).timestamp(), at(-40).timestamp()
    full = {
        "lane": "full",
        "rc": None,
        "pytest_rc": 0,
        "load": 5.0,
        "procs": 120,
        "mem_mb": 12000,
        "workers_started": 12,
        "tests": {"n": 100},
        "units": {"units": {"tests/unit/test_a.py": [3.0, 9.0], "tests/integration/test_b.py": [1.0, 1.0]}},
    }
    rows = [
        _run(inside, "r1"),
        _run(inside, "r1"),
        _run(before, "r0"),
        _run(inside, "w1", project="other"),
        _run(inside, "f1", wall_s=600.0, cpu_s=3600.0, **full),
        _run(inside, "f2", wall_s=700.0, cpu_s=3600.0, **{**full, "load": 40.0}),
    ]
    history = tmp_path / "history.jsonl"
    history.write_text("\n".join(json.dumps(r) for r in rows[1:]) + "\n", encoding="utf-8")
    (tmp_path / "history.d").mkdir()
    month = WINDOW.start.strftime("%Y-%m")
    with gzip.open(tmp_path / "history.d" / f"{month}.jsonl.gz", "wt", encoding="utf-8") as handle:
        handle.write(json.dumps(rows[0]) + "\n")
    (tmp_path / "test_a.py").write_text("import subprocess\nsubprocess.run(['true'])\n", encoding="utf-8")
    args = Namespace(history=str(history), calm_load=20.0, ci_logs="")
    result = testlock_history.collect(args, WINDOW)
    assert result["runs"] == 3
    assert result["lanes"] == {"targeted": [1, 36.0], "full": [2, 7200.0]}
    assert result["full_passed"] == 2 and len(result["calm"]) == 1
    assert result["per_file"]["tests/unit/test_a.py"] == (3.0, 9.0)
    assert testlock_history.directory_of("tests/unit/api/wake_push/test_x.py") == "unit/api"
    assert testlock_history.directory_of("tests/integration/test_x.py") == "tests/integration 根目录"
    assert testlock_history.exit_code({"tests": {"ledger": {"rc": 1}}}) == 1
    text = testlock_history.render(result)
    assert "**2.0 核时**" in text
    assert "| 目录 | 墙钟占比 | CPU 占比 |" in text


def test_spawning_criterion_reads_the_test_files(tmp_path):
    (tmp_path / "a.py").write_text("proc = await asyncio.create_subprocess_exec('x')\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("assert 1\n", encoding="utf-8")
    assert testlock_history.spawning_files(tmp_path, ["a.py", "b.py", "missing.py"]) == {"a.py"}


def _cpu(span_s, process_ms, loop_ms, keys):
    return {"span_s": span_s, "process_ms": process_ms, "children_ms": 0.0, "loop_ms": loop_ms, "keys": keys}


def test_cpu_rows_of_one_hour_are_summed_and_split():
    rows = [
        (
            "",
            rollup(
                "2026-12-01T10",
                {"POST /api/hooks/event|hook-or-mcp": 900},
                cpu=_cpu(
                    3600.0,
                    1000.0,
                    600.0,
                    {"request POST /api/hooks/event": {"n": 900, "loop_ms": 300.0, "thread_ms": 50.0}},
                ),
            ),
        ),
        (
            "",
            rollup(
                "2026-12-01T10",
                {"GET /api/teams|dashboard": 100},
                pid=2,
                cpu=_cpu(
                    1800.0,
                    800.0,
                    400.0,
                    {
                        "request POST /api/hooks/event": {"n": 10, "loop_ms": 100.0, "thread_ms": 0.0},
                        "task StateReaper._reap_loop": {"n": 0, "loop_ms": 50.0, "thread_ms": 0.0},
                    },
                ),
            ),
        ),
        ("", rollup("2026-12-01T11", {"GET /api/teams|dashboard": 5}, cpu=_cpu(3600.0, 36.0, 30.0, {}))),
        ("", rollup("2026-12-01T12", {"GET /api/teams|dashboard": 5})),
    ]
    hours = cpu.merge_hours(rows)
    ten = hours["2026-12-01T10"]
    assert ten["requests"] == 1000
    assert ten["cpu"]["keys"]["request POST /api/hooks/event"] == {"n": 910, "loop_ms": 400.0, "thread_ms": 50.0}
    derived = cpu.derive(ten["cpu"], cpu.wall_s(ten["cpu"]))
    assert derived["core_pct"] == pytest.approx(100 * 1800 / 3_600_000)
    assert derived["unattributed_loop_ms"] == pytest.approx(1000.0 - 450.0)
    assert derived["other_threads_ms"] == pytest.approx(1800.0 - 1000.0 - 50.0)
    assert hours["2026-12-01T12"]["cpu"] is None
    idle = cpu.group([{"bucket": "2026-12-01T11", **hours["2026-12-01T11"]}])
    assert idle["wall_s"] == 3600.0 and idle["requests"] == 5


def test_cpu_section_says_so_when_no_rollup_carries_the_field(db):
    result = cpu.collect(Namespace(db=str(db), idle_max_requests=100, top=3), WINDOW)
    assert cpu.render(result) == "无 cpu 字段（窗口内共 3 条 rollup、2 个小时桶）。"


def test_cpu_section_groups_idle_and_busy_hours(tmp_path):
    path = tmp_path / "os.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for bucket, total, keys in (
        (
            "2026-12-01T10",
            5000,
            {"scope state_reaper.watermark_backfill": {"n": 60, "loop_ms": 10.0, "thread_ms": 0.0}},
        ),
        ("2026-12-01T11", 3, {}),
    ):
        data = rollup(bucket, {"POST /api/hooks/event|hook-or-mcp": total}, cpu=_cpu(3600.0, 360_000.0, 100.0, keys))
        conn.execute(
            "INSERT INTO events (type, data, timestamp) VALUES ('api.request_rollup', ?, ?)",
            (json.dumps(data), stored(at(2))),
        )
    conn.commit()
    conn.close()
    result = cpu.collect(Namespace(db=str(path), idle_max_requests=100, top=3), WINDOW)
    assert result["groups"]["空闲小时"]["hours"] == 1 and result["groups"]["负载小时"]["requests"] == 5000
    text = cpu.render(result)
    assert "| 小时（UTC 桶） | 请求数 | 进程占一核 |" in text
    assert "scope state_reaper.watermark_backfill n=60" in text
    assert "| 空闲小时 | 1 | 3 | 10.0% |" in text


def test_summary_estimates_hook_cpu_from_saved_sections(tmp_path):
    cc = {
        "tool_calls": 100,
        "workflow_reminder_calls": 80,
        "tool_names": {},
        "prompts": 10,
        "stop_os_processes": {"send_event.py": 5},
        "subagent_files": 1,
        "compacts": 0,
        "main_files": 2,
    }
    cases = [
        {"key": key, "cpu_p50": 70.0}
        for key in (
            "send_event_pre",
            "send_event_post",
            "send_event_stop",
            "workflow_reminder",
            "channel_unread",
            "context_tracker",
            "watermark_prompt",
        )
    ] + [{"key": "watermark_post", "cpu_p50": 30.0}]
    sections = {
        "transcripts": {"cc": cc},
        "hookbench": {"cases": cases},
        "usage": {
            "hosts": {"codex": {"calls": 50, "sessions": 2}},
            "window": {"days": 30.0},
            "hourly": {"hours": 10, "session_hours": 20},
            "tools": {"declared": 3, "zero": 1, "declared_calls": 10, "top10_calls": 10, "top20_calls": 10},
        },
    }
    for name, result in sections.items():
        common.write_json(tmp_path / f"{name}.json", {"result": result})
    result = summary.collect(Namespace(source=str(tmp_path)), WINDOW)
    estimate = result["estimate"]
    rows = {r["category"]: r for r in estimate["rows"]}
    assert rows["CC PostToolUse agent_watermark"]["cpu_s"] == pytest.approx(100 * 30.0 / 1000)
    assert rows["Codex Pre 与 Post send_event_codex（推断）"]["processes"] == 100
    assert estimate["processes"] == 100 + 80 + 100 + 100 + 0 + 30 + 5 + 7 + 100
    items = dict((name, text) for _, name, text in result["items"])
    assert items["Codex 用量观测表"] == "（缺 db 的结果）"
    assert "CC 每次工具调用平均起 3.80 个" in items["hook 进程"]
    assert "| 类别 | 进程数 | CPU 秒 |" in summary.render(result)


def test_command_line_prints_a_section_and_saves_it(db, tmp_path, capsys):
    out = tmp_path / "out"
    assert cli.main(["cpu", "--db", str(db), "--until", "2026-12-21", "--json", "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["section"] == "cpu" and printed["result"]["rollups"] == 3
    assert json.loads((out / "cpu.json").read_text(encoding="utf-8"))["result"] == printed["result"]


def test_every_heavy_section_names_testlock_in_its_help():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if a.dest == "section")
    for section in cli.SECTIONS:
        help_text = sub.choices[section.NAME].format_help()
        assert ("testlock run --site local" in help_text) == section.HEAVY, section.NAME
    assert {s.NAME for s in cli.LIGHT} == {"procs", "hooks", "routes", "cpu"}
