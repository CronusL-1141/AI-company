"""The Codex helper can retire only the process it originally started."""

from __future__ import annotations

import os
import socket
import time

import pytest

from aiteam.paths import API_HOST, api_url_for
from aiteam.runtime import registry, restart
from aiteam.runtime.lifecycle import retire_owned
from aiteam.types import RuntimeStatus


def test_retire_owned_does_not_retire_a_different_or_reused_process(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "AITEAM_DATA_DIR", "TMPDIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    db = tmp_path / "helper.db"
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    with socket.socket() as reserved:
        reserved.bind((API_HOST, 0))
        port = reserved.getsockname()[1]
    url = api_url_for(port)
    monkeypatch.setattr(restart, "stop_local_api", lambda *_a, **_k: pytest.fail("unexpected stop"))
    deadline = time.monotonic() + 3
    with registry.startup_lock(db, deadline):
        previous = RuntimeStatus(ok=True, state="paused", paused=True, db_path=str(db), url=url, port=port)
        registry.save(db, previous, configured_url=url)
        checkpoint = registry.snapshot(db)
        result = retire_owned(db, url, os.getpid(), 0, deadline)
    assert not result.ok and result.reason == "ownership_unverified"
    assert registry.snapshot(db) == checkpoint
