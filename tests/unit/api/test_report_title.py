"""A report's title for the reports page: the heading its content opens with.

Agents name a report by a topic slug (``login-retry-review``); the person reading the list
wants the heading the report opens with. The list and the detail both answer it, derived from
the stored content on every read, so nothing is written for it and an old row has one too.
Each case saves through the real route, then reads back over separate requests.
"""

from __future__ import annotations

import sqlite3

import pytest
from testlib import http_json

CASES = [
    ("opens-with-heading", "# 新界面第五步：报告与用量\n\n正文", "新界面第五步：报告与用量"),
    ("blank-lines-first", "\n\n  ## Closing hashes ##  \nbody", "Closing hashes"),
    ("heading-later", "First a paragraph.\n\n# Not the title", ""),
    ("no-space-after-hash", "#hashtag line\nbody", ""),
]


@pytest.fixture()
def api(hook_server, tmp_path):
    port, database, _ = hook_server
    base = f"http://127.0.0.1:{port}"
    status, made = http_json(base, "POST", "/api/projects", {"name": "reports", "root_path": str(tmp_path / "reports")})
    assert status in (200, 201), made
    return base, database, made["data"]["id"]


def test_the_list_and_the_detail_name_the_heading_a_report_opens_with(api):
    base, database, project = api
    saved = {}
    for topic, content, _ in CASES:
        status, body = http_json(base, "POST", "/api/reports",
                                 {"author": "builder", "topic": topic, "content": content}, {"X-Project-Id": project})
        assert status == 201, body
        saved[topic] = body["id"]

    status, listed = http_json(base, "GET", f"/api/reports?project_id={project}")
    assert status == 200, listed
    by_topic = {row["topic"]: row for row in listed}
    for topic, content, title in CASES:
        assert by_topic[topic]["title"] == title, topic
        status, detail = http_json(base, "GET", f"/api/reports/{saved[topic]}")
        assert status == 200, detail
        assert (detail["title"], detail["content"]) == (title, content)

    # Derived on read: the stored rows keep the content as given and gain nothing.
    con = sqlite3.connect(database)
    try:
        columns = [row[1] for row in con.execute("PRAGMA table_info(reports)")]
        stored = dict(con.execute("SELECT topic, content FROM reports WHERE project_id = ?", (project,)).fetchall())
    finally:
        con.close()
    assert "title" not in columns
    assert stored == {topic: content for topic, content, _ in CASES}
