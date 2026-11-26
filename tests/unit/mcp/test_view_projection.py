"""列表工具精简投影视图（views.py）单测。

规格：docs/tool-loading-design.md §4。核心不变量：
- id 等后续调用键永远完整保留；
- 语义内容降级为截断摘要而非删除；
- fields 参数只认 compact/all（含 full 别名），其余显式报错。
"""

from __future__ import annotations

from aiteam.mcp._error_recovery import get_task_conflict_recovery
from aiteam.mcp.tools.views import (
    ECO_LIST_HINT,
    EVENT_HINT,
    TASK_WALL_HINT,
    compact_event_row,
    compact_memo_receipt,
    compact_profile_row,
    compact_task_row,
    excerpt,
    fold_task_memos,
    resolve_view,
)


class TestResolveView:
    def test_default_and_compact(self):
        assert resolve_view("") == "compact"
        assert resolve_view("compact") == "compact"
        assert resolve_view(" Compact ") == "compact"

    def test_full_aliases(self):
        assert resolve_view("all") == "all"
        assert resolve_view("full") == "all"
        assert resolve_view("ALL") == "all"

    def test_unknown_rejected(self):
        assert resolve_view("summary") is None
        assert resolve_view("min") is None


class TestExcerpt:
    def test_short_text_unchanged(self):
        assert excerpt("短文本", 80) == "短文本"

    def test_long_text_truncated_with_ellipsis(self):
        text = "字" * 100
        out = excerpt(text, 80)
        assert len(out) == 81
        assert out.endswith("…")

    def test_none_and_empty(self):
        assert excerpt(None, 80) == ""
        assert excerpt("", 80) == ""


class TestCompactTaskRow:
    def _task(self, **overrides):
        base = {
            "id": "1279bdd9-35da-4b20-b44d-7de60282f1c0",
            "title": "讨论⑩：RangeID fencing 防双写",
            "description": "仅讨论不实施。" + "机制细节" * 50,
            "status": "pending",
            "priority": "high",
            "horizon": "mid",
            "score": 90.0,
            "assigned_to": None,
            "tags": ["讨论"],
            "depends_on": [],
            "config": {},
            "team_id": None,
            "result": None,
            "subtasks": [],
        }
        base.update(overrides)
        return base

    def test_id_kept_intact(self):
        row = compact_task_row(self._task())
        assert row["id"] == "1279bdd9-35da-4b20-b44d-7de60282f1c0"

    def test_description_truncated_not_dropped(self):
        row = compact_task_row(self._task())
        assert row["desc"].startswith("仅讨论不实施。")
        assert row["desc"].endswith("…")
        assert len(row["desc"]) <= 81

    def test_internal_fields_dropped(self):
        row = compact_task_row(self._task())
        for key in ("config", "team_id", "depth", "order", "parent_id"):
            assert key not in row

    def test_sparse_signals_only_when_present(self):
        plain = compact_task_row(self._task())
        assert "result" not in plain
        assert "depends_on" not in plain
        assert "subtask_count" not in plain
        rich = compact_task_row(
            self._task(
                result="修复完成" * 40,
                depends_on=["dep-1"],
                subtasks=[{"id": "s1"}, {"id": "s2"}],
            )
        )
        assert rich["result"].endswith("…")
        assert rich["depends_on"] == ["dep-1"]
        assert rich["subtask_count"] == 2

    def test_empty_tags_normalised(self):
        assert compact_task_row(self._task(tags=None))["tags"] == []

    def test_status_note_and_latest_progress_excerpted(self):
        progress = {"content": "进展" * 80, "author": "builder", "timestamp": "2026-11-25T20:00:00+00:00"}
        row = compact_task_row(self._task(status_note="说明" * 100, latest_progress=progress))
        assert row["status_note"].startswith("说明") and len(row["status_note"]) == 81
        assert len(row["latest_progress"]["content"]) == 81
        assert row["latest_progress"]["author"] == "builder"
        assert row["latest_progress"]["timestamp"] == progress["timestamp"]
        assert len(progress["content"]) == 160  # the source row is not mutated

    def test_empty_management_signals_are_left_out(self):
        row = compact_task_row(self._task(
            revision=0, status_note="", latest_progress=None, waiting_on=None, block_reason=None,
            waiting_user=False, waiting_user_subtasks=[], executor_stopped=False, management_hints=[],
            subtask_progress={"completed": 0, "total": 0},
        ))
        assert row["revision"] == 0
        for key in ("status_note", "latest_progress", "waiting_on", "block_reason", "waiting_user",
                    "waiting_user_subtasks", "executor_stopped", "management_hints", "subtask_progress"):
            assert key not in row, key

    def test_management_signals_that_say_something_are_kept(self):
        waiting = {"kind": "user", "target_id": None, "reason": "等拍板"}
        row = compact_task_row(self._task(
            waiting_on=waiting, block_reason="waiting", waiting_user=True, executor_stopped=True,
            management_hints=["等用户：等拍板"], subtask_progress={"completed": 1, "total": 2},
        ))
        assert row["waiting_on"] == waiting and row["block_reason"] == "waiting"
        assert row["waiting_user"] is True and row["executor_stopped"] is True
        assert row["management_hints"] == ["等用户：等拍板"]
        assert row["subtask_progress"] == {"completed": 1, "total": 2}


class TestTaskMemoProjections:
    MEMOS = [
        {"id": "m1", "timestamp": "2026-11-25T01:00:00+00:00", "author": "a",
         "content": "旧" * 300, "type": "decision"},
        {"id": "m2", "timestamp": "2026-11-25T02:00:00+00:00", "author": "b",
         "content": "新" * 300, "type": "progress"},
    ]

    def test_task_status_fold_keeps_count_and_latest_only(self):
        task = {"id": "t1", "description": "描述" * 200,
                "config": {"memo": self.MEMOS, "task_management": {"revision": 3}}}
        folded = fold_task_memos({"success": True, "data": task})
        assert folded["data"]["config"] == {"task_management": {"revision": 3}}
        assert folded["data"]["description"] == task["description"]
        assert folded["data"]["memo_summary"]["count"] == 2
        latest = folded["data"]["memo_summary"]["latest"]
        assert (latest["id"], latest["author"], latest["type"]) == ("m2", "b", "progress")
        assert len(latest["preview"]) == 81
        assert "memo" in task["config"]  # the API result is not mutated

    def test_task_status_fold_without_memos_or_on_error(self):
        empty = fold_task_memos({"success": True, "data": {"id": "t2", "config": {}}})
        assert empty["data"]["memo_summary"] == {"count": 0}
        error = {"success": False, "error": "HTTP 404: Not Found"}
        assert fold_task_memos(error) is error

    def test_memo_receipt_drops_the_content(self):
        receipt = compact_memo_receipt({"success": True, "data": self.MEMOS[1]})
        assert receipt["data"] == {"id": "m2", "timestamp": self.MEMOS[1]["timestamp"], "author": "b",
                                   "type": "progress", "preview": "新" * 80 + "…"}
        assert receipt["view"] == "compact" and 'fields="all"' in receipt["hint"]
        refused = {"success": False, "safety": {"category": "invisible_unicode"}}
        assert compact_memo_receipt(refused) is refused


class TestTaskConflictRecovery:
    def test_each_blocking_key_names_its_way_out(self):
        assert "depends_on=[]" in get_task_conflict_recovery({"blocked_by": ["t1"], "waiting_on": None})
        assert "waiting_on={}" in get_task_conflict_recovery({"blocked_by": [], "waiting_on": {"kind": "user"}})
        assert 'parent_id=""' in get_task_conflict_recovery({"open_subtasks": [{"id": "c1"}]})
        assert "expected_revision" in get_task_conflict_recovery({"current_revision": 0})

    def test_nothing_named_gives_no_recovery(self):
        assert get_task_conflict_recovery({"message": "x", "blocked_by": [], "waiting_on": None}) == ""


class TestCompactEventRow:
    def test_summary_prefers_intent_summary(self):
        row = compact_event_row(
            {
                "id": "e1",
                "type": "intent.agent_working",
                "source": "agent:x",
                "timestamp": "2026-07-14T10:00:00",
                "data": {
                    "intent_summary": "正在使用 Bash",
                    "tool_input_summary": "别选我",
                },
                "entity_id": None,
                "state_snapshot": None,
            }
        )
        assert row["summary"] == "正在使用 Bash"
        assert row["ts"] == "2026-07-14T10:00:00"
        # 恒空占位字段不进精简行
        assert "entity_id" not in row
        assert "state_snapshot" not in row

    def test_unknown_payload_falls_back_to_json_excerpt(self):
        row = compact_event_row(
            {"id": "e2", "type": "custom", "source": "s", "data": {"foo": "bar"}}
        )
        assert "foo" in row["summary"]

    def test_empty_payload_gives_empty_summary(self):
        row = compact_event_row({"id": "e3", "type": "t", "source": "s", "data": None})
        assert row["summary"] == ""


class TestCompactProfileRow:
    def test_projection_and_language_normalised(self):
        row = compact_profile_row(
            {
                "id": "p1",
                "repo_full_name": "n8n-io/n8n",
                "stars": 195894,
                "language": None,
                "stage_status": "queued",
                "one_line_summary": "可视化工作流自动化平台",
                "topics": ["a"] * 20,
                "canonical_id": "github/n8n-io/n8n",
            }
        )
        assert row == {
            "repo": "n8n-io/n8n",
            "stars": 195894,
            "lang": "",
            "status": "queued",
            "summary": "可视化工作流自动化平台",
        }

    def test_summary_falls_back_to_excerpt_then_description(self):
        row = compact_profile_row(
            {"repo_full_name": "a/b", "description_excerpt": "excerpt 版"}
        )
        assert row["summary"] == "excerpt 版"
        row2 = compact_profile_row({"repo_full_name": "a/b", "description": "desc 版"})
        assert row2["summary"] == "desc 版"


class TestHints:
    def test_hints_declare_not_missing_and_escape_hatch(self):
        for hint in (TASK_WALL_HINT, EVENT_HINT, ECO_LIST_HINT):
            assert "非字段缺失" in hint
            assert 'fields="all"' in hint
