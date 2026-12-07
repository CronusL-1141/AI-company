"""Report IDs by prefix end to end: MCP report tools -> real uvicorn -> SQLite file.

Task walls, memos and hand-off notes name reports by their first 8 characters, as
they name tasks; report_read only took the full UUID, so every such reference cost
a 404 and a report_list round trip (usage feedback from other projects, 11-26).
A prefix now resolves the way a task prefix does: at least 8 characters of the
UUID form, a unique match returns the report, several answer 409 with candidates.
Reports are not project-scoped by full ID, and a prefix matches across all
projects in the same way.

Every case goes through the stock MCP tools (real ``_api_call``) or plain HTTP
with a project header, and reads stored rows back over a sqlite3 connection of its own.
"""

from __future__ import annotations

import sqlite3

import pytest
from mcp.server.fastmcp import FastMCP
from testlib import call_tool, http_json

from aiteam.mcp import _base as mcp_base
from aiteam.mcp.tools import reports as report_tools
from aiteam.storage.repository import StorageRepository

SHARED = "abcdef01-1234-4567-8901-123456789abc"
SHARED_2 = "abcdef01-1234-4567-8901-923456789abc"


def _execute(database, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(database)
    try:
        with con:
            return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture()
def world(hook_server, monkeypatch, tmp_path):
    """Two projects; the MCP session under test is bound to the first, as the server binds itself."""
    port, database, _ = hook_server
    api = f"http://127.0.0.1:{port}"
    pids = [http_json(api, "POST", "/api/projects", {"name": name, "root_path": str(tmp_path / name)})[1]["data"]["id"]
            for name in ("here", "elsewhere")]
    monkeypatch.setenv("AITEAM_API_URL", api)
    monkeypatch.setattr(mcp_base, "PROJECT_DIR", "")
    monkeypatch.setattr(mcp_base, "_session_project_id", pids[0])
    mcp = FastMCP("report-prefix")
    report_tools.register(mcp)

    def save(topic: str, content: str, *, report_id: str = "", project_id: str = "") -> str:
        """Through report_save in the session's project, or straight to the API for another one."""
        if project_id:
            status, saved = http_json(api, "POST", "/api/reports",
                                      {"author": "builder", "topic": topic, "content": content},
                                      {"X-Project-Id": project_id})
            assert status == 201, saved
        else:
            saved = call_tool(mcp, "report_save", {"author": "builder", "topic": topic, "content": content})
            assert saved["success"] is True, saved
        if report_id:
            _execute(database, "UPDATE reports SET id = ? WHERE id = ?", (report_id, saved["id"]))
            return report_id
        return saved["id"]

    return {"api": api, "database": database, "mcp": mcp, "save": save, "pids": pids,
            "headers": {"X-Project-Id": pids[0]}}


def _get(world, path: str) -> tuple[int, dict]:
    return http_json(world["api"], "GET", path, headers=world["headers"])


def test_unique_prefix_reads_the_stored_report_across_requests(world):
    mcp, database = world["mcp"], world["database"]
    report_id = world["save"]("prefix-read", "# 报告正文\n跨请求读回")

    status, body = _get(world, f"/api/reports/{report_id[:8]}")
    assert status == 200, body
    assert body["id"] == report_id
    read = call_tool(mcp, "report_read", {"report_id": report_id[:8]})
    assert read["success"] is True, read
    assert read["id"] == report_id
    (stored,) = _execute(database, "SELECT content FROM reports WHERE id = ?", (report_id,))
    assert read["content"] == body["content"] == stored[0] == "# 报告正文\n跨请求读回"
    # Either case, and a prefix that stops on a hyphen, name the same report.
    assert _get(world, f"/api/reports/{report_id[:9].upper()}")[1]["id"] == report_id
    # A full ID keeps its exact lookup.
    assert _get(world, f"/api/reports/{report_id}")[1]["id"] == report_id


def test_prefix_without_a_match_is_404_naming_the_way_out(world):
    world["save"]("present", "正文")
    status, body = _get(world, "/api/reports/0000000a")
    assert status == 404, body
    assert "report_list" in body["detail"] and "8" in body["detail"]
    assert _get(world, "/api/reports/00000000-0000-0000-0000-000000000000")[0] == 404
    read = call_tool(world["mcp"], "report_read", {"report_id": "0000000a"})
    assert read["success"] is False and read["_error_category"] == "resource_not_found"


def test_shared_prefix_is_409_listing_candidates_from_every_project(world):
    """A prefix matches in all projects, as a full report ID reads: the 409 lists both."""
    mcp, database, (here, elsewhere) = world["mcp"], world["database"], world["pids"]
    # Candidate titles carrying business keywords must not turn the 409 into another category.
    world["save"]("权限说明", "一", report_id=SHARED)
    world["save"]("不存在的路径", "二", report_id=SHARED_2, project_id=elsewhere)

    status, body = _get(world, "/api/reports/abcdef01")
    assert status == 409, body
    detail = body["detail"]
    assert detail["error"] == "ambiguous_report_prefix" and detail["prefix"] == "abcdef01"
    assert {row["id"]: row["topic"] for row in detail["candidates"]} == {SHARED: "权限说明", SHARED_2: "不存在的路径"}
    assert detail["truncated"] is False
    owners = dict(_execute(database, "SELECT id, project_id FROM reports WHERE id IN (?, ?)", (SHARED, SHARED_2)))
    assert owners == {SHARED: here, SHARED_2: elsewhere}
    read = call_tool(mcp, "report_read", {"report_id": "abcdef01"})
    assert read["success"] is False and read["error"].startswith("HTTP 409")
    assert read["_error_category"] == "conflict"
    # A longer prefix tells them apart, across projects too.
    assert _get(world, f"/api/reports/{SHARED_2[:25]}")[1]["id"] == SHARED_2


@pytest.mark.parametrize("bad", ["1234567", "abcdef0g", "123456781", "12345678--", "1" * 37,
                                 "zzzzzzzz-1234-4567-8901-123456789abc"],
                         ids=["too-short", "non-hex", "missing-hyphen", "extra-hyphen", "too-long",
                              "full-length-non-hex"])
def test_malformed_id_is_400_without_a_candidate_query(world, monkeypatch, bad):
    async def forbidden(*args, **kwargs):
        pytest.fail("A malformed ID must not reach the query")

    monkeypatch.setattr(StorageRepository, "find_report_prefix_candidates", forbidden, raising=False)
    status, body = _get(world, f"/api/reports/{bad}")
    assert status == 400, body


@pytest.mark.parametrize("raw", ["abcdef01/", "abcdef01?garbage", "abcdef01#fragment", "abcdef01%3F", ""],
                         ids=["slash", "query", "fragment", "percent", "empty"])
def test_report_read_refuses_characters_outside_an_id_before_any_request(world, monkeypatch, raw):
    """A valid prefix followed by URL syntax used to reach the API as that prefix (307 for a slash)."""
    world["save"]("present", "正文", report_id=SHARED)

    def no_request(*args, **kwargs):
        pytest.fail("report_read must refuse the ID before building a URL")

    monkeypatch.setattr(report_tools, "_api_call", no_request)
    read = call_tool(world["mcp"], "report_read", {"report_id": raw})
    assert read["success"] is False and read["_error_category"] == "bad_request", read


@pytest.mark.parametrize(("matches", "truncated"), [(20, False), (21, True)], ids=["exactly-shown", "one-more"])
def test_ambiguous_listing_says_when_it_was_cut(world, matches, truncated):
    for index in range(matches):
        world["save"](f"topic-{index}", "正文", report_id=f"bbbbbbbb-0000-4000-8000-{index:012x}")
    status, body = _get(world, "/api/reports/bbbbbbbb")
    assert status == 409, body
    detail = body["detail"]
    assert len(detail["candidates"]) == 20 and detail["truncated"] is truncated
