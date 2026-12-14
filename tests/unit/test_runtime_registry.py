"""The runtime registry during upgrades from address-only API records."""

from __future__ import annotations

import json

import pytest

from aiteam.paths import api_port_file
from aiteam.runtime import registry
from aiteam.storage.local_service import hold_service_lock, service_record_path
from aiteam.types import RuntimeProvider, RuntimeStatus


def test_batch_two_record_keeps_its_fixed_address_without_claiming_service(tmp_path):
    database = tmp_path / "test.db"
    entry = {"url": "http://127.0.0.1:9174", "port": 9174, "pid": 321}
    service_record_path(database).write_text(json.dumps({database.name: entry}), encoding="utf-8")

    status = registry.load(database)

    assert status.url == entry["url"]
    assert status.port == entry["port"]
    assert status.state == "stopped"
    assert status.manager == "external"
    assert status.created_at is None
    assert status.provider is None
    assert registry.snapshot(database) == entry


@pytest.mark.parametrize("contents", ["{bad JSON", '{"test.db":{"url":"http://127.0.0.1:9174","port":9175}}'],
                         ids=["bad-json", "contradictory-address"])
def test_unreadable_registry_retains_evidence(tmp_path, contents):
    database = tmp_path / "test.db"
    state = RuntimeStatus(ok=True, state="stopped", manager="on_demand", paused=False)
    record = service_record_path(database)
    record.write_text(contents, encoding="utf-8")

    with pytest.raises(registry.RuntimeConflict, match="服务记录") as caught:
        registry.load(database)
    assert caught.value.reason == "ownership_unknown"
    with pytest.raises(registry.RuntimeConflict, match="服务记录"):
        registry.save(database, state)
    assert record.read_text(encoding="utf-8") == contents


def test_control_write_keeps_ready_identity_and_selected_provider(tmp_path):
    database = tmp_path / "test.db"
    provider = RuntimeProvider(kind="source", code_root=str(tmp_path), python="/installed/python")
    observed = RuntimeStatus(ok=True, state="running", url="http://127.0.0.1:9174", port=9174,
                             created_at=100, provider=provider)
    with hold_service_lock(database):
        registry.publish_ready(database, observed)
    ready = registry.load(database)

    registry.save(database, RuntimeStatus(ok=True, state="paused", paused=True,
                                         url="http://127.0.0.1:9175", port=9175, pid=1))

    paused = registry.load(database)
    assert paused.state == "paused"
    assert paused.url == ready.url
    assert paused.pid == ready.pid
    assert paused.created_at == ready.created_at
    assert paused.provider == ready.provider


@pytest.mark.parametrize("changed", ["pid", "created_at", "url"])
def test_a_delayed_start_receipt_cannot_change_the_successor_selection(tmp_path, changed):
    database = tmp_path / "service.db"
    original = RuntimeProvider(kind="source", code_root=str(tmp_path / "first"), python="/first/python")
    successor = RuntimeProvider(kind="source", code_root=str(tmp_path / "second"), python="/second/python")
    live = RuntimeStatus(ok=True, state="running", manager="center", url="http://127.0.0.1:9174",
                         created_at=101.0, provider=successor)
    with hold_service_lock(database):
        registry.publish_ready(database, live)
        ready = registry.load(database)
        before = service_record_path(database).read_bytes()
        stale = "http://127.0.0.1:9175" if changed == "url" else getattr(ready, changed) + 1
        late = ready.model_copy(update={"manager": "on_demand", "provider": original, "started": True,
                                        changed: stale})
        with pytest.raises(registry.RuntimeConflict) as error:
            registry.save(database, late)
        assert error.value.reason == "ownership_unknown"
        assert service_record_path(database).read_bytes() == before
        assert registry.load(database).provider == successor


def test_center_configured_url_survives_until_ready_and_rollback_is_per_database(tmp_path):
    database = tmp_path / "test.db"
    peer = tmp_path / "other.db"
    stopped = RuntimeStatus(ok=True, state="stopped", manager="center")
    checkpoint = registry.snapshot(database)
    assert checkpoint is None
    registry.save(peer, stopped, configured_url="http://127.0.0.1:9175")
    registry.save(database, stopped, configured_url="http://127.0.0.1:9174")
    center = registry.load(database)
    assert (center.url, center.port, center.state, center.pid) == ("http://127.0.0.1:9174", 9174, "stopped", None)

    with hold_service_lock(database), pytest.raises(registry.RuntimeConflict, match="仍有服务在运行"):
        registry.restore(database, checkpoint)
    registry.restore(database, checkpoint)
    assert registry.load(database) is None
    assert registry.load(peer).url == "http://127.0.0.1:9175"


def test_configured_address_does_not_inherit_old_listener_identity(tmp_path):
    database = tmp_path / "test.db"
    running = RuntimeStatus(ok=True, state="running", url="http://127.0.0.1:9174", created_at=100)
    with hold_service_lock(database):
        registry.publish_ready(database, running)
    registry.save(database, running, configured_url="http://127.0.0.1:9175")

    status = registry.load(database)
    assert status.url == "http://127.0.0.1:9175"
    assert status.state == "stopped"
    assert status.pid is None and status.created_at is None
    assert registry.snapshot(database)["url"] == running.url


def test_failed_first_launch_can_restore_the_legacy_port_and_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    database = tmp_path / "test.db"
    port_file = api_port_file()
    checkpoint = registry.snapshot_legacy_port(port_file)
    assert checkpoint == (None, None)
    registry.publish_legacy_port(database, "http://127.0.0.1:9174", None)
    assert registry.port_owner(port_file) == database.resolve()

    registry.restore_legacy_port(database, port_file, checkpoint, attempted_port=9174)

    assert registry.snapshot_legacy_port(port_file) == checkpoint
