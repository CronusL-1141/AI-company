"""hook_versions' lifetime rule, on real files in tmp_path (design §3.5).

* An update's cleanup never deletes a stub, whatever the registration says: a retired
  entry keeps a stub that runs nothing, and only ``remove`` deletes stubs.
* ``remove`` first waits until the registration has settled (a running session still
  runs what it held before the last change), then reads it once: while it runs a file
  ``remove`` would delete, nothing is removed. A registration written during the wait
  counts.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from aiteam.hooks import hook_versions as hv


@pytest.fixture()
def settle(monkeypatch):
    monkeypatch.setenv("AITEAM_HOOK_SETTLE_SECONDS", "5")


def _release(mark: str, *entries: str) -> hv.Release:
    files = {name: f"# {name} {mark}\n".encode() for name in entries}
    files["hook_core.py"] = f"# core {mark}\n".encode()
    return hv.Release(mark, files, entries)


def _chain(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "config"
    chain = root / "hooks" / "ai-team-os"
    chain.mkdir(parents=True)
    return root, chain, root / "settings.json"


def _register(settings: Path, *scripts: str, age: float = 0.0) -> None:
    hooks = [{"type": "command", "command": f'"python3" "${{CLAUDE_CONFIG_DIR}}/hooks/ai-team-os/{script}"'}
             for script in scripts]
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": hooks}]}}), encoding="utf-8")
    stamp = time.time() - age
    os.utime(settings, (stamp, stamp))


def _install(root: Path, chain: Path, release: hv.Release) -> None:
    hv.apply(hv.plan(root, chain, release, installed_by="source"), owner={"installed_by": "source"})


def test_a_cleanup_never_deletes_a_stub(tmp_path, settle) -> None:
    """A7: the entry gone.py was retired two versions ago and nothing registers it any more; its stub stays."""
    root, chain, settings = _chain(tmp_path)
    old, middle, new = _release("1", "keep.py", "gone.py"), _release("2", "keep.py"), _release("3", "keep.py")
    for release in (old, middle, new):
        _install(root, chain, release)
    for path in [*(chain / "versions" / old.name).rglob("*"), chain / "versions" / old.name]:
        os.utime(path, (0, 0))
    _register(settings, "keep.py", age=3600)

    removed = hv.prune(root, chain)

    assert removed.versions == [old.name] and not (chain / "versions" / old.name).exists()
    assert hv.stub_at(root, chain / "gone.py") and hv.stub_at(root, chain / "keep.py")


def test_remove_holds_everything_while_the_registration_still_runs_a_stub(tmp_path, settle) -> None:
    root, chain, settings = _chain(tmp_path)
    _install(root, chain, _release("1", "keep.py"))
    _register(settings, "keep.py", age=3600)
    held = hv.remove(root, chain, registration_file=settings, sleep=pytest.fail)
    assert not held.files and [note.state for note in held.kept] == ["in_use"]
    assert "keep.py" in str(held.kept[0]) and hv.stub_at(root, chain / "keep.py")


@pytest.mark.parametrize(("age", "low", "high"), [(1.0, 3.5, 4.0), (-86400.0, 4.9, 5.0)],
                         ids=["withdrawn-a-second-ago", "stamped-a-day-ahead"])
def test_remove_waits_for_the_withdrawal_to_settle_then_removes(tmp_path, settle, age, low, high) -> None:
    root, chain, settings = _chain(tmp_path)
    _install(root, chain, _release("1", "keep.py"))
    _register(settings, age=age)
    waited = []
    removed = hv.remove(root, chain, registration_file=settings, sleep=waited.append)
    assert len(waited) == 1 and low < waited[0] <= high  # never longer than the settle time itself
    assert removed.files and not chain.exists()


def test_remove_reads_the_registration_after_its_wait(tmp_path, settle) -> None:
    """A11: an installer that registers the chain again while ``remove`` waits keeps every file it runs."""
    root, chain, settings = _chain(tmp_path)
    _install(root, chain, _release("1", "keep.py"))
    _register(settings)  # just withdrawn

    def registered_again(_seconds: float) -> None:
        _register(settings, "keep.py")

    held = hv.remove(root, chain, registration_file=settings, sleep=registered_again)

    assert not held.files and [note.state for note in held.kept] == ["in_use"]
    assert hv.stub_at(root, chain / "keep.py") and (chain / "CURRENT").is_file()


def test_a_crlf_checkout_writes_the_ledgered_stub(tmp_path, monkeypatch) -> None:
    """A Windows clone with core.autocrlf holds entry_stub.py with CRLF; the stub written is the LF bytes."""
    source = Path(hv.__file__).with_name(hv.STUB_SOURCE).read_bytes()
    assert b"\r\n" not in source and hv.sha256(source) in hv.STUB_SHA256
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / hv.STUB_SOURCE).write_bytes(source.replace(b"\n", b"\r\n"))
    monkeypatch.setattr(hv, "__file__", str(checkout / "hook_versions.py"))
    assert hv.stub_bytes() == source

    root, chain, _settings = _chain(tmp_path)
    _install(root, chain, _release("1", "keep.py"))
    assert hv.stub_at(root, chain / "keep.py") and (chain / "keep.py").read_bytes() == source
