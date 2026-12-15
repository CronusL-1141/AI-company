"""Multi-root operations stage everything before publishing the first adapter."""

from __future__ import annotations

import pytest

from aiteam.desktop import layout
from aiteam.types import AdapterResult


@pytest.fixture
def installed(package, sandbox):
    from aiteam.desktop import install

    program = sandbox / "desktop"
    program.touch()
    return install.window_installation(program, explicit=True)


class FakeConnection:
    """The same typed request/result contract, with a real filesystem boundary at each commit."""

    def __init__(self):
        self.calls = []
        self.abort = None
        self.interrupt = None

    def __call__(self, target, action, phase, operation):
        from aiteam.desktop.adapter_state import read_state, write_state
        from aiteam.types import AdapterTarget

        assert isinstance(target, AdapterTarget)
        self.calls.append((target.host, phase))
        if phase != "preview":
            assert operation
        result = AdapterResult(host=target.host, root=target.root, ok=True, changed=True,
                               provider=target.provider, transport="http" if target.host == "codex" else "stdio")
        if self.abort == (target.host, phase):
            return result.model_copy(update={"ok": False, "reason": "edited", "message": "用户已更改"})
        file = target.root / "fixture"
        if phase == "prepare":
            write_state(target, {"operation": operation, "old": file.read_text()})
        if phase == "commit":
            assert read_state(target)["operation"] == operation
            file.write_text(action)
        if phase == "undo":
            old = read_state(target).get("old")
            if old and file.read_text() == action:
                file.write_text(old)
        if phase == "finish":
            write_state(target, {})
        if self.interrupt == (target.host, phase):
            raise KeyboardInterrupt
        return result


@pytest.fixture
def operation(installed, sandbox, monkeypatch):
    from aiteam.desktop import adapters

    mock = FakeConnection()
    monkeypatch.setattr(adapters, "execute", mock)
    targets = []
    for host in ("cc", "codex"):
        profile = sandbox / host
        profile.mkdir()
        (profile / "fixture").write_text("original")
        targets.append(adapters.select(host, profile))
    return mock, targets


def test_preview_does_not_write_a_receipt_or_create_locks(operation, installed):
    from aiteam.desktop import adapters

    mock, targets = operation
    before = {p: p.stat().st_mtime_ns for p in installed.rglob("*")}
    results = adapters.change(targets, "connect", dry_run=True)
    assert all(r.ok for r in results)
    assert mock.calls == [("cc", "preview"), ("codex", "preview")]
    assert {p: p.stat().st_mtime_ns for p in installed.rglob("*")} == before


def test_duplicate_physical_target_is_prepared_only_once(operation, installed):
    from aiteam.desktop import adapters

    mock, targets = operation
    results = adapters.change([*targets, targets[0]], "connect")
    assert len(results) == 2
    assert mock.calls[:6] == [("cc", "preview"), ("codex", "preview"), ("cc", "prepare"),
                              ("codex", "prepare"), ("cc", "commit"), ("codex", "commit")]
    assert [record.root for record in adapters.registered(installed)] == [target.root for target in targets]
    adapters.change([targets[0]], "disconnect")
    assert [r.host for r in adapters.registered(installed)] == ["codex"]


def test_profile_alias_with_a_different_mcp_scope_is_refused(operation):
    from aiteam.desktop import adapters

    mock, targets = operation
    cc = targets[0]
    with pytest.raises(layout.PackageError) as exc:
        adapters.change([cc, cc.model_copy(update={"global_config": cc.root / "other.json"})], "connect")
    assert exc.value.reason == "profile_conflict"
    assert not mock.calls


def test_one_roots_refusal_preserves_the_first_and_the_second(operation, installed):
    from aiteam.desktop import adapters

    mock, targets = operation
    mock.abort = ("codex", "commit")
    with pytest.raises(layout.PackageError, match="用户已更改"):
        adapters.change(targets, "connect")
    for item in targets:
        assert (item.root / "fixture").read_text() == "original"
    assert not adapters.registered(installed)
    assert not adapters.pending(installed)


@pytest.mark.parametrize("phase", ["prepare", "commit", "finish"])
def test_recovery_uses_persisted_progress_after_an_interruption(operation, installed, monkeypatch, phase):
    from aiteam.desktop import adapters

    mock, targets = operation
    mock.interrupt = ("cc", phase)
    with pytest.raises(KeyboardInterrupt):
        adapters.change(targets, "connect")
    assert adapters.pending(installed)
    monkeypatch.setattr(adapters, "execute", FakeConnection())
    with pytest.raises(layout.PackageError) as exc:
        adapters.change(targets, "disconnect")
    assert exc.value.reason == "pending_operation"
    adapters.recover(installed)
    for item in targets:
        expected = "connect" if phase == "finish" else "original"
        assert (item.root / "fixture").read_text() == expected
    assert bool(adapters.registered(installed)) == (phase == "finish")
    assert not adapters.pending(installed)


def test_registered_host_keeps_the_physical_folder_and_fixed_service_port(installed, sandbox, monkeypatch):
    from aiteam import paths
    from aiteam.desktop import adapters

    folder = sandbox / "configuration"
    folder.mkdir()
    paths.api_port_file().write_text("8765")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    target = adapters.select("cc", folder)
    assert target.global_config == paths.cc_global_config()
    assert target.root == folder.resolve()
    assert target.api_url == paths.api_url_for(8765)
    assert target.version_dir == layout.selected_version(installed)
    assert target.materials == target.version_dir / "materials"
