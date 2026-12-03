"""What the API keeps of a compaction.

A finished compaction (PostCompact) is recorded as ``session.compact_completed``,
the compaction marker other designs read. The checkpoint (a PreCompact snapshot
injected after compaction) is retired with its routes (task 96b711b2): the brief
re-injected after compaction carries what the context needs, and the events it
wrote stay in the database, readable, with no path that deletes them.

The app runs on the shared isolated server (conftest ``hook_server``: a temporary
SQLite file, the app's own startup replaced), and each case reads back from that
file. The paths a developer's shell may name for the database and the audit
records point at a folder of this test, which must stay empty.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime

import pytest

from aiteam.types import EventType

SESSION = "80d0cc5e-186a-4948-9e99-39ecfcf17730"
# Where the API process resolves its database and writes its audit records (AITEAM_DATA_DIR is
# dropped for the whole run by tests/conftest.py).
INHERITED_PATHS = ("AITEAM_DB_PATH", "AITEAM_DIAGNOSTICS_DIR", "AITEAM_UNREAD_AUDIT_PATH", "XDG_STATE_HOME",
                   "XDG_CACHE_HOME")


@pytest.fixture()
def inherited(tmp_path, monkeypatch):
    """Every path variable set as a shell may set it, all into one folder; it must stay empty."""
    folder = tmp_path / "inherited"
    for name in INHERITED_PATHS:
        monkeypatch.setenv(name, str(folder / name.lower()))
    yield folder
    assert not folder.exists() or not any(folder.iterdir()), sorted(path.name for path in folder.iterdir())


@pytest.fixture()
def api(inherited, hook_server):
    port, database, _ = hook_server
    return f"http://127.0.0.1:{port}", database


def _call(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


def _events(database, event_type: str) -> list[dict]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as con:
        rows = con.execute("SELECT source, data FROM events WHERE type = ?", (event_type,)).fetchall()
    return [{"source": source, "data": json.loads(data)} for source, data in rows]


def test_a_finished_compaction_is_recorded(api):
    base, database = api
    status, _ = _call(f"{base}/api/hooks/event", "POST", {
        "hook_event_name": "PostCompact", "session_id": SESSION, "trigger": "auto", "compact_summary": "x" * 4321,
    })
    assert status == 200
    (event,) = _events(database, "session.compact_completed")
    assert event["data"]["summary_chars"] == 4321
    # 摘要正文不入库：压缩后它本来就在模型上下文里，存一份是重复也是膨胀
    assert "compact_summary" not in event["data"] and "xxxx" not in json.dumps(event["data"])


def test_the_checkpoint_routes_are_gone_and_old_checkpoints_stay(api):
    base, database = api
    with sqlite3.connect(database) as con:  # a checkpoint an earlier version wrote
        con.execute(
            "INSERT INTO events (id, type, source, data, timestamp, origin_node) VALUES (?, ?, ?, ?, ?, '')",
            (str(uuid.uuid4()), EventType.SESSION_COMPACT_CHECKPOINT.value, f"session:{SESSION}",
             json.dumps({"trigger": "auto"}), datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")),
        )
    posted, _ = _call(f"{base}/api/hooks/compact-checkpoint", "POST", {"session_id": SESSION, "trigger": "auto"})
    read, _ = _call(f"{base}/api/hooks/compact-checkpoint?session_id={SESSION}")
    assert posted in (404, 405) and read == 404  # 405: another route shares the path
    status, kept = _call(f"{base}/api/events?event_type={EventType.SESSION_COMPACT_CHECKPOINT.value}")
    assert status == 200
    assert [event["source"] for event in kept["data"]] == [f"session:{SESSION}"]
    assert [event["source"] for event in _events(database, EventType.SESSION_COMPACT_CHECKPOINT.value)] == [
        f"session:{SESSION}"]
