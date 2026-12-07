"""Unit tests for MCP error recovery strategy mapping.

Covers:
- _error_recovery module helpers (get_http_recovery, get_connection_recovery, get_business_recovery)
- _api_call in _base.py attaches _recovery and _error_category on HTTP errors
- _api_call attaches recovery on URLError / generic exceptions
- Existing successful responses are unchanged
"""

from __future__ import annotations

import json
import urllib.error
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest

from aiteam.mcp._base import _api_call
from aiteam.mcp._error_recovery import (
    GUARDRAIL_REFUSAL_DETAIL,
    classify_http_error,
    get_business_recovery,
    get_connection_recovery,
    get_http_recovery,
)

# ============================================================
# get_http_recovery
# ============================================================


class TestGetHttpRecovery:
    def test_404_returns_resource_not_found(self):
        info = get_http_recovery(404)
        assert info["category"] == "resource_not_found"
        assert "_recovery" not in info  # field name is "recovery" not "_recovery"
        assert "recovery" in info

    def test_409_returns_conflict(self):
        info = get_http_recovery(409)
        assert info["category"] == "conflict"

    def test_422_returns_validation_error(self):
        info = get_http_recovery(422)
        assert info["category"] == "validation_error"

    def test_500_returns_server_error(self):
        info = get_http_recovery(500)
        assert info["category"] == "server_error"
        assert "os_health_check" in info["recovery"]

    def test_unknown_5xx_falls_back_to_500(self):
        info = get_http_recovery(503)
        # 503 is explicitly mapped
        assert info["category"] == "service_unavailable"

    def test_unmapped_5xx_falls_back_to_server_error(self):
        # 599 has no entry, should fall back to 500 category
        info = get_http_recovery(599)
        assert info["category"] == "server_error"

    def test_unmapped_4xx_returns_empty(self):
        # 418 I'm a Teapot — not in map, not 5xx
        info = get_http_recovery(418)
        assert info == {}


# ============================================================
# get_connection_recovery
# ============================================================


class TestGetConnectionRecovery:
    def test_connection_refused(self):
        info = get_connection_recovery("Connection refused")
        assert info["category"] == "api_unavailable"

    def test_timeout(self):
        info = get_connection_recovery("timed out waiting for server")
        assert info["category"] == "timeout"

    def test_generic_connect_string(self):
        info = get_connection_recovery("Failed to connect to host")
        assert info["category"] == "api_unavailable"

    def test_unknown_error_falls_back(self):
        info = get_connection_recovery("some weird ssl error")
        assert info["category"] == "unknown"


# ============================================================
# get_business_recovery
# ============================================================


class TestGetBusinessRecovery:
    def test_not_found_english(self):
        assert get_business_recovery("Task not found in database") == "resource_not_found"

    def test_not_found_chinese(self):
        assert get_business_recovery("该资源不存在") == "resource_not_found"

    def test_conflict_already_exists(self):
        assert get_business_recovery("Team already exists") == "conflict"

    def test_state_conflict_ended(self):
        assert get_business_recovery("会议已结束，无法操作") == "state_conflict"

    def test_permission(self):
        assert get_business_recovery("permission denied for this action") == "permission_denied"

    def test_no_match_returns_empty(self):
        assert get_business_recovery("everything is fine") == ""

    def test_case_insensitive(self):
        assert get_business_recovery("NOT FOUND") == "resource_not_found"


# ============================================================
# _api_call — HTTP errors attach recovery fields
# ============================================================


def _make_http_error(code: int, reason: str = "Error", body: bytes = b"") -> urllib.error.HTTPError:
    resp = MagicMock()
    resp.read.return_value = body
    return urllib.error.HTTPError(url="http://localhost:8000/test", code=code,
                                  msg=reason, hdrs={}, fp=BytesIO(body))


class TestApiCallHttpErrors:
    @patch("aiteam.mcp._base.open_api")
    def test_404_has_recovery_fields(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(404, "Not Found", b'{"detail":"not found"}')
        result = _api_call("GET", "/api/nonexistent")
        assert result["success"] is False
        assert result["_error_category"] == "resource_not_found"
        assert len(result["_recovery"]) > 0

    @patch("aiteam.mcp._base.open_api")
    def test_409_has_conflict_category(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(409, "Conflict", b'{"detail":"already exists"}')
        result = _api_call("POST", "/api/teams")
        assert result["success"] is False
        # business keyword "already exists" upgrades category
        assert result["_error_category"] == "conflict"

    @patch("aiteam.mcp._base.open_api")
    def test_422_has_validation_category(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(422, "Unprocessable Entity")
        result = _api_call("POST", "/api/tasks")
        assert result["_error_category"] == "validation_error"

    @patch("aiteam.mcp._base.open_api")
    def test_500_has_server_error_and_health_check_hint(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(500, "Internal Server Error")
        result = _api_call("GET", "/api/teams")
        assert result["_error_category"] == "server_error"
        assert "os_health_check" in result["_recovery"]

    @patch("aiteam.mcp._base.open_api")
    def test_error_preserves_existing_fields(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(404, "Not Found", b'{}')
        result = _api_call("GET", "/api/tasks/bad-id")
        # Original fields still present
        assert "error" in result
        assert "detail" in result
        assert result["success"] is False

    @patch("aiteam.mcp._base.open_api")
    def test_business_keyword_in_body_overrides_category(self, mock_open_api):
        # 404 base category is resource_not_found, body also says "not found" → stays resource_not_found
        mock_open_api.side_effect = _make_http_error(404, "Not Found", b'{"detail":"task not found"}')
        result = _api_call("GET", "/api/tasks/123")
        assert result["_error_category"] == "resource_not_found"

    @patch("aiteam.mcp._base.open_api")
    def test_409_with_already_exists_body(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(409, "Conflict", b'{"detail":"Team already exists"}')
        result = _api_call("POST", "/api/teams")
        # business "already exists" → conflict
        assert result["_error_category"] == "conflict"


# ============================================================
# classify_http_error: structure (Guardrail shape, status) before body keywords
# ============================================================

# The body aiteam.api.middleware answers a refused request with (400). The flagged
# field's path echoes the caller's own key names, one of them a business keyword.
GUARDRAIL_BODY = json.dumps({
    "detail": GUARDRAIL_REFUSAL_DETAIL,
    "violations": ["tasks.0.permission_note: destructive shell command"],
    "_hint": "输入包含危险模式，请检查请求内容",
}, ensure_ascii=False)
# Its oversized-body refusal (413) is the same policy, with its own status and mapping.
OVERSIZED_BODY = json.dumps({"detail": "请求体过大，已被安全策略拒绝", "max_bytes": 2097152,
                             "_hint": "请求体超过 2MB 上限，请拆分或缩减内容"}, ensure_ascii=False)
REFUSAL_SHAPES = [
    GUARDRAIL_BODY,
    json.dumps({"detail": GUARDRAIL_REFUSAL_DETAIL}, ensure_ascii=False),
    json.dumps({"violations": ["description: code injection (eval)"]}),
]


class TestClassifyHttpError:
    @pytest.mark.parametrize("body", REFUSAL_SHAPES, ids=["full", "detail-only", "violations-only"])
    def test_guardrail_refusal_gets_its_own_category_and_rewrite_guidance(self, body):
        info = classify_http_error(400, body)
        assert info["category"] == "guardrail_rejected"
        assert "改写" in info["recovery"] and "请求格式错误" not in info["recovery"]

    def test_other_400s_keep_the_bad_request_mapping(self):
        for body in ('{"detail": "parent_id 无法解析"}', "not json", ""):
            assert classify_http_error(400, body) == {
                "category": "bad_request", "recovery": get_http_recovery(400)["recovery"]}

    def test_oversized_body_keeps_its_status_mapping(self):
        assert classify_http_error(413, OVERSIZED_BODY) == {"category": "unknown", "recovery": ""}

    def test_ambiguous_prefix_stays_a_conflict_whatever_the_candidate_titles_say(self):
        body = json.dumps({"detail": {"error": "ambiguous_report_prefix", "prefix": "abcdef01", "candidates": [
            {"id": "abcdef01-1", "topic": "权限说明"}, {"id": "abcdef01-2", "topic": "不存在的路径"}]}},
            ensure_ascii=False)
        assert classify_http_error(409, body)["category"] == "conflict"

    def test_only_the_catch_all_400_is_refined_by_keywords(self):
        # The meetings route refuses a message to an ended meeting with a 400.
        assert classify_http_error(400, '{"detail": "会议已结束，无法发送消息"}')["category"] == "state_conflict"
        assert classify_http_error(404, '{"detail": "Team already exists"}')["category"] == "resource_not_found"
        assert classify_http_error(410, '{"detail": "Task not found"}') == {"category": "unknown", "recovery": ""}

    @patch("aiteam.mcp._base.open_api")
    def test_api_call_keeps_the_ended_meeting_refinement(self, mock_open_api):
        body = json.dumps({"detail": "会议已结束，无法发送消息"}, ensure_ascii=False).encode()
        mock_open_api.side_effect = _make_http_error(400, "Bad Request", body)
        assert _api_call("POST", "/api/meetings/m/messages", {})["_error_category"] == "state_conflict"

    @patch("aiteam.mcp._base.open_api")
    def test_api_call_uses_the_classification(self, mock_open_api):
        mock_open_api.side_effect = _make_http_error(400, "Bad Request", GUARDRAIL_BODY.encode())
        result = _api_call("POST", "/api/projects/p/tasks/batch", {"tasks": []})
        assert (result["_error_category"], result["_recovery"]) == tuple(
            classify_http_error(400, GUARDRAIL_BODY).values())


# ============================================================
# _api_call — connection/generic errors attach recovery fields
# ============================================================


class TestApiCallConnectionErrors:
    @patch("aiteam.mcp._base.open_api")
    def test_url_error_connection_refused(self, mock_open_api):
        mock_open_api.side_effect = urllib.error.URLError("Connection refused")
        result = _api_call("GET", "/api/teams")
        assert result["success"] is False
        assert result["_error_category"] == "api_unavailable"
        assert len(result["_recovery"]) > 0
        # Original hint still present
        assert "hint" in result

    @patch("aiteam.mcp._base.open_api")
    def test_url_error_timeout(self, mock_open_api):
        mock_open_api.side_effect = urllib.error.URLError("timed out")
        result = _api_call("GET", "/api/teams")
        assert result["success"] is False
        assert result["_error_category"] == "timeout"

    @patch("aiteam.mcp._base.open_api")
    def test_generic_exception(self, mock_open_api):
        mock_open_api.side_effect = RuntimeError("unexpected ssl failure")
        result = _api_call("GET", "/api/teams")
        assert result["success"] is False
        assert "_error_category" in result
        assert "_recovery" in result


# ============================================================
# _api_call — successful responses are unchanged
# ============================================================


class TestApiCallSuccessUnchanged:
    @patch("aiteam.mcp._base.open_api")
    def test_success_has_no_recovery_fields(self, mock_open_api):
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = json.dumps({"success": True, "data": []}).encode()
        mock_open_api.return_value = mock_resp

        result = _api_call("GET", "/api/teams")
        assert result["success"] is True
        assert "_recovery" not in result
        assert "_error_category" not in result
