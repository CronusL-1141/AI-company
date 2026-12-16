"""Service update receipts and the provenance of an editable installation."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from aiteam.runtime import coordinator, import_roots, installer, provider, registry
from aiteam.types import RuntimeStatus


@pytest.mark.parametrize("failure", [
    "shutdown_failed", "shutdown_timeout", "replacement_unverified", "preflight_failed",
])
def test_failed_transition_is_not_a_successful_update(failure, monkeypatch, tmp_path, capsys):
    db = tmp_path / "isolated.db"
    monkeypatch.setattr(registry, "selected_db", lambda: db)
    failed = RuntimeStatus(ok=False, state="running", reason=failure, message="无法确认原服务。")
    monkeypatch.setattr(coordinator, "upgrade_running", Mock(return_value=failed))

    assert installer.main(Path(provider.current().code_root).parent, []) != 0
    text = capsys.readouterr().out
    assert "aiteam service status" in text and "[OK]" not in text


def test_manual_url_suppresses_local_inspection(tmp_path, monkeypatch):
    db = tmp_path / "service.db"
    db.touch()
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:24521")
    monkeypatch.setattr(coordinator, "observe", Mock(side_effect=AssertionError))
    result = coordinator.upgrade_running(db)
    assert result.reason == "manual_api_url"
    assert not list(tmp_path.glob("api-*"))


def test_editable_evidence_must_predate_process_and_already_match_the_checkout(tmp_path, monkeypatch):
    root = tmp_path / "site-packages"
    root.mkdir()
    old, other = tmp_path / "original", tmp_path / "new"
    for path in (old, other):
        (path / "aiteam").mkdir(parents=True)
        (path / "aiteam" / "__init__.py").touch()
    marker = root / "_editable_impl_ai_team_os.pth"
    # The provenance check should see the same marker regardless of pytest's Python layout.
    monkeypatch.setattr(import_roots, "_site_roots", lambda python, env: iter((root,)))
    marker.write_text(str(old))
    before = import_roots.before_pip(old)
    assert before and import_roots.before_pip(other) is None
    # Start with two known instants to avoid depending on the filesystem clock's resolution.
    birth = before[1] / 1e9 + 2
    later = int((birth + 1) * 1e9)
    monkeypatch.setattr(import_roots, "_editable", lambda directory: (old, later))
    args = (Path(sys.executable), {"PYTHONNOUSERSITE": "1"}, tmp_path)
    assert import_roots.import_root(*args, started=birth) is None
    assert import_roots.import_root(*args, started=birth, previous=before) == old
    assert import_roots.import_root(*args, started=birth - 4, previous=before) is None


def test_old_center_entry_only_prints_a_manual_refresh(tmp_path, monkeypatch, capsys):
    from aiteam.runtime import center

    db = tmp_path / "isolated.db"
    monkeypatch.setattr(registry, "selected_db", lambda: db)
    monkeypatch.setattr(center, "needs_refresh", lambda path: path == db)
    monkeypatch.setattr(center, "restart", Mock(side_effect=AssertionError))
    assert installer.main(Path(provider.current().code_root).parent, []) == 0
    assert "scripts/install_center_launchd.py --apply" in capsys.readouterr().out
    assert not db.exists()


def test_deferred_editable_upgrade_is_bound_to_one_listener_and_is_not_a_selection(tmp_path):
    db = tmp_path / "one.db"
    db.touch()
    live = RuntimeStatus(ok=True, state="running", manager="on_demand", provider=provider.current(),
                         url="http://127.0.0.1:40681", pid=128, created_at=123.5, detail={"legacy": True})
    registry.defer_legacy_upgrade(db, live)

    # No URL, PID or provider is published on behalf of the old server.
    saved = registry.load(db)
    assert saved.state == "stopped" and not (saved.url or saved.pid or saved.provider)
    assert registry.deferred_provider(db, live.pid, live.created_at, live.url) == live.provider
    assert registry.deferred_provider(db, live.pid + 1, live.created_at, live.url) is None
    assert registry.deferred_provider(db, live.pid, live.created_at + 1, live.url) is None
    assert registry.deferred_provider(db, live.pid, live.created_at, "http://127.0.0.1:45672") is None
    assert registry.deferred_provider(db.with_name("two.db"), live.pid, live.created_at, live.url) is None

    # A subsequent explicit management choice overrides a postponed update.
    registry.save(db, live.model_copy(update={"state": "paused", "paused": True}))
    assert registry.deferred_provider(db, live.pid, live.created_at, live.url) is None
    with pytest.raises(registry.RuntimeConflict, match="启动来源已变化"):
        registry.defer_legacy_upgrade(db, live)
    assert registry.load(db).paused
