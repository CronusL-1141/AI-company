"""B matrix of design §10.4, Codex side: role and hook entries x every file situation.

Each cell installs the real adapter into a tmp Codex home, puts one role file
(``agents/builder.toml``), one entry stub at the observer root
(``send_event_codex.py``) or one file of the version folder CURRENT names
(``versions/<name>/hook_core.py``, docs/atomic-install-design.md §3.2) into a
situation, and runs update, status, uninstall and the E13 detector. The action
table decides the outcome; the hook transaction refuses as a whole (RuntimeError,
the CLI's error exit) where the table says so.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OLD = b'name = "x"\ndescription = "old"\n'
MINE = b"# the user's own\n"
ROLE_SITUATIONS = ("current", "stale", "users", "missing", "file-link", "folder-link-empty",
                   "folder-link-dangling", "same-name-folder", "unknown")
HOOK_SITUATIONS = ("current", "stale", "users", "missing", "file-link", "same-name-folder", "unknown")


@pytest.fixture()
def adapter(tmp_path, monkeypatch):
    home = tmp_path / "home"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:49152")
    spec = importlib.util.spec_from_file_location("codex_adapter_matrix", ROOT / "scripts" / "codex_adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(*args: str) -> int:
        return module.main([*args, "--codex-home", str(codex_home), "--python", sys.executable])

    assert run("install") == 0
    return module, codex_home, run


def _situate(module, codex_home: Path, target: Path, situation: str, record_key: str, tmp_path: Path):
    """Put ``target`` into ``situation``; returns (the user's path to compare, its bytes) or (None, None)."""
    receipt_path = codex_home / "hooks" / module.OBSERVER_DIRNAME / module.META_NAME
    elsewhere = tmp_path / "dotfiles"
    elsewhere.mkdir()
    if situation == "stale":
        target.write_bytes(OLD)
        receipt = json.loads(receipt_path.read_text("utf-8"))
        receipt[record_key][target.name] = hashlib.sha256(OLD).hexdigest()
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    elif situation in ("users", "unknown"):
        target.write_bytes(MINE)
        if situation == "unknown":
            target.chmod(0)
        return target, MINE
    elif situation == "missing":
        target.unlink()
    elif situation == "file-link":
        (elsewhere / target.name).write_bytes(MINE)
        target.unlink()
        target.symlink_to(elsewhere / target.name)
        return elsewhere / target.name, MINE
    elif situation == "same-name-folder":
        target.unlink()
        target.mkdir()
        (target / "inside").write_bytes(MINE)
        return target / "inside", MINE
    elif situation.startswith("folder-link"):
        folder = target.parent
        for path in folder.iterdir():
            path.unlink()
        folder.rmdir()
        folder.symlink_to(elsewhere if situation == "folder-link-empty" else tmp_path / "gone",
                          target_is_directory=True)
        return elsewhere, None
    return None, None


def _check_untouched(keep: Path | None, before: bytes | None, target: Path) -> None:
    if target.exists() and not target.is_symlink() and target.is_file():
        target.chmod(0o644)
    if keep is not None and before is not None:
        assert keep.read_bytes() == before
    elif keep is not None:
        assert list(keep.iterdir()) == []


def _e13(codex_home: Path) -> dict[str, int]:
    from aiteam.services.notices.detectors import codex_copies as copies

    copies._receipt_at.cache_clear()
    copies._distribution.cache_clear()
    return {hit.variant: hit.params["n"] for hit in copies.CodexCopiesDetector()._inspect()}


def _running(module, codex_home: Path) -> Path:
    """The version folder CURRENT names."""
    observer = codex_home / "hooks" / module.OBSERVER_DIRNAME
    return observer / "versions" / (observer / "CURRENT").read_text().strip()


STUB = (ROOT / "src" / "aiteam" / "hooks" / "entry_stub.py").read_bytes()


ROLE_E13 = {"current": {}, "stale": {"": 1}, "users": {"modified": 1}, "missing": {"missing": 1},
            "file-link": {}, "folder-link-empty": {}, "folder-link-dangling": {}, "same-name-folder": {"modified": 1},
            "unknown": {"unknown": 1}}


@pytest.mark.parametrize("situation", ROLE_SITUATIONS)
@pytest.mark.parametrize("entry", ["update", "status", "uninstall", "e13"])
def test_role_entries(adapter, tmp_path, capsys, entry, situation) -> None:
    module, codex_home, run = adapter
    target = codex_home / "agents" / "builder.toml"
    shipped = (ROOT / "plugin" / "harness" / "codex" / "agents" / "builder.toml").read_bytes()
    keep, before = _situate(module, codex_home, target, situation, "agents", tmp_path)
    capsys.readouterr()
    try:
        if entry == "update":
            assert run("update", "--no-migrate-data") == 0
            if keep is None:
                assert target.read_bytes() == shipped
        elif entry == "status":
            assert module.status(ROOT, codex_home, Path(sys.executable)) == (1 if situation == "missing" else 0)
        elif entry == "uninstall":
            assert run("uninstall", "--apply") == 0
            if situation in ("current", "stale"):
                assert not os.path.lexists(target)
        else:
            assert _e13(codex_home) == ROLE_E13[situation]
        out = capsys.readouterr().out
    finally:
        _check_untouched(keep, before, target)
    if keep is not None and entry in ("update", "uninstall"):
        named = target if not situation.startswith("folder") else target.parent
        assert str(named) in out, out


HOOK_E13 = {"current": {}, "stale": {"": 1}, "users": {"modified": 1}, "missing": {"missing": 1},
            "file-link": {}, "same-name-folder": {"modified": 1}, "unknown": {"unknown": 1}}
# The hook transaction refuses as a whole (a user-edited hook too, without an explicit allowance).
REFUSED = {"users", "file-link", "same-name-folder", "unknown"}


@pytest.mark.parametrize("situation", HOOK_SITUATIONS)
@pytest.mark.parametrize("entry", ["update", "status", "uninstall", "e13"])
def test_hook_entries(adapter, tmp_path, capsys, entry, situation) -> None:
    """An entry stub at the observer root: the receipt's rule, with every stub the ledger lists the adapter's."""
    module, codex_home, run = adapter
    target = codex_home / "hooks" / module.OBSERVER_DIRNAME / "send_event_codex.py"
    keep, before = _situate(module, codex_home, target, situation, "sha256", tmp_path)
    capsys.readouterr()
    try:
        if entry == "update":
            if situation in REFUSED:
                with pytest.raises(RuntimeError, match="hook|链接"):
                    run("update", "--no-migrate-data")
            else:
                assert run("update", "--no-migrate-data") == 0 and target.read_bytes() == STUB
        elif entry == "status":
            # Only a missing stub fails status (an update writes it); the receipt's rule names an older stub,
            # the user's bytes, a link and unknown, and hook_versions.current keeps the user's things there.
            assert module.status(ROOT, codex_home, Path(sys.executable)) == (1 if situation == "missing" else 0)
        elif entry == "uninstall":
            assert run("uninstall", "--apply") == 0
            assert str(module.OBSERVER_DIRNAME) not in (codex_home / "hooks.json").read_text("utf-8")
            if situation in ("current", "stale"):
                assert not os.path.lexists(target)
            elif keep is not None:
                assert str(target) in capsys.readouterr().out
        else:
            assert _e13(codex_home) == HOOK_E13[situation]
    finally:
        _check_untouched(keep, before, target)


VERSION_SITUATIONS = ("current", "users", "missing", "file-link", "same-name-folder", "unknown")
# What hook_versions.current() reports about the folder CURRENT names, as E13 maps it.
VERSION_E13 = {"current": {}, "users": {"modified": 1}, "missing": {"missing": 1}, "file-link": {"modified": 1},
               "same-name-folder": {"modified": 1}, "unknown": {"unknown": 1}}


@pytest.mark.parametrize("situation", VERSION_SITUATIONS)
@pytest.mark.parametrize("entry", ["update", "status", "uninstall", "e13"])
def test_version_folder_entries(adapter, tmp_path, capsys, entry, situation) -> None:
    """One file of the version folder CURRENT names: never changed once written, judged by its manifest.

    The update writes a missing file again and refuses anything else that differs (the
    folder has to be moved away first); uninstall keeps such a folder whole and names it.
    """
    module, codex_home, run = adapter
    folder = _running(module, codex_home)
    target = folder / "hook_core.py"
    shipped = (ROOT / "plugin" / "harness" / "codex" / "hooks" / "hook_core.py").read_bytes()
    keep, before = _situate(module, codex_home, target, situation, "sha256", tmp_path)
    capsys.readouterr()
    try:
        if entry == "update":
            if situation in ("current", "missing"):
                assert run("update", "--no-migrate-data") == 0 and target.read_bytes() == shipped
            else:
                with pytest.raises(RuntimeError, match="was modified|your own link|not a plain file|cannot be read"):
                    run("update", "--no-migrate-data")
        elif entry == "status":  # only a missing file fails; anything else off the manifest is named
            assert module.status(ROOT, codex_home, Path(sys.executable)) == (1 if situation == "missing" else 0)
            assert situation == "current" or "不完整" in capsys.readouterr().out
        elif entry == "uninstall":
            assert run("uninstall", "--apply") == 0
            assert str(module.OBSERVER_DIRNAME) not in (codex_home / "hooks.json").read_text("utf-8")
            if situation == "current":
                assert not os.path.lexists(folder)
            else:  # the folder differs from its manifest: kept whole, named
                assert os.path.lexists(folder / ".manifest.json") and str(folder) in capsys.readouterr().out
        else:
            assert _e13(codex_home) == VERSION_E13[situation]
    finally:
        _check_untouched(keep, before, target)


# ---------------------------------------------------------------------------
# The rows the action table gained when every adapter path went through inspect (task 0daeae48)
# ---------------------------------------------------------------------------

def _observer(module, codex_home: Path) -> Path:
    return codex_home / "hooks" / module.OBSERVER_DIRNAME


def _flatten(module, codex_home: Path) -> list[Path]:
    """Turn the install into what an adapter before version folders left: every hook file copied to the root,
    recorded by name and digest in the receipt, no CURRENT, no versions. Returns the root copies."""
    import shutil

    observer = _observer(module, codex_home)
    shutil.rmtree(observer / "versions")
    (observer / "CURRENT").unlink()
    names = module._hook_files(module._surface(ROOT))
    for name in names:
        shutil.copy2(ROOT / "plugin" / "harness" / "codex" / "hooks" / name, observer / name)
    receipt_path = observer / module.META_NAME
    receipt = json.loads(receipt_path.read_text("utf-8"))
    receipt.update(files=list(names), sha256={name: hashlib.sha256((observer / name).read_bytes()).hexdigest()
                                              for name in names})
    for key in ("hook_version", "previous_hook_version"):
        receipt.pop(key, None)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    return [observer / name for name in names]


def test_uninstall_without_a_receipt_keeps_same_byte_hooks_as_the_users(adapter, capsys) -> None:
    """No receipt proves nothing: a flat hook copy with the shipped bytes is the user's, kept and named."""
    module, codex_home, run = adapter
    observer = _observer(module, codex_home)
    _flatten(module, codex_home)
    (observer / module.META_NAME).unlink()
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    out = capsys.readouterr().out
    hook = observer / "hook_core.py"
    assert hook.read_bytes() == (ROOT / "plugin" / "harness" / "codex" / "hooks" / "hook_core.py").read_bytes()
    assert str(hook) in out and module.OBSERVER_DIRNAME not in (codex_home / "hooks.json").read_text("utf-8")
    summary = out[out.index("保留下来的文件"):]  # the end of the run lists what stays and how to remove it
    assert f"  {hook}（回执里没有它，OS 证明不了是自己的）" in summary and "手动删除" in summary


def test_uninstall_without_a_receipt_still_removes_what_proves_itself(adapter, capsys) -> None:
    """Design §3.2/§3.3: an entry stub is the OS's by the stub ledger and a version folder by its manifest, so
    a versioned install without its receipt still goes as a whole; the user's file beside it stays, named."""
    module, codex_home, run = adapter
    observer = _observer(module, codex_home)
    (observer / module.META_NAME).unlink()
    mine = observer / "my_notes.txt"
    mine.write_bytes(MINE)
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    out = capsys.readouterr().out
    assert sorted(path.name for path in observer.iterdir()) == ["my_notes.txt"]
    assert f"  {mine}（回执里没有它" in out and module.OBSERVER_DIRNAME not in (codex_home / "hooks.json").read_text()


def test_uninstall_removes_retired_files_that_still_hold_the_recorded_bytes(adapter) -> None:
    module, codex_home, run = adapter
    observer = _observer(module, codex_home)
    retired, edited = observer / "old_hook.py", observer / "old_edited.py"
    retired.write_bytes(OLD)
    edited.write_bytes(MINE)
    receipt_path = observer / module.META_NAME
    receipt = json.loads(receipt_path.read_text("utf-8"))
    receipt["retired_files"] = ["old_edited.py", "old_hook.py"]
    receipt["retired_sha256"] = {name: hashlib.sha256(OLD).hexdigest() for name in receipt["retired_files"]}
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    assert run("uninstall", "--apply") == 0
    assert not os.path.lexists(retired) and edited.read_bytes() == MINE


def test_uninstall_through_a_linked_observer_folder_withdraws_the_registration(adapter, tmp_path, capsys) -> None:
    """The observer folder is the user's link: everything under it stays and is named; the registration goes."""
    module, codex_home, run = adapter
    observer = _observer(module, codex_home)
    elsewhere = tmp_path / "dotfiles-observer"
    observer.rename(elsewhere)
    observer.symlink_to(elsewhere, target_is_directory=True)

    def files() -> dict:
        return {path.relative_to(elsewhere): path.read_bytes() for path in elsewhere.rglob("*") if path.is_file()}

    before = files()
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    out = capsys.readouterr().out
    assert str(observer) in out and str(elsewhere) in out
    assert files() == before
    assert module.OBSERVER_DIRNAME not in (codex_home / "hooks.json").read_text("utf-8")


def _run_bootstrap(codex_home: Path, module) -> None:
    """Codex runs a hook: the stub binds the version folder, whose modules Python compiles in place."""
    import subprocess

    with socket.socket() as probe:  # a local port nothing listens on: the API is down
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    run = subprocess.run([sys.executable, str(_observer(module, codex_home) / "session_bootstrap_codex.py")],
                         input=json.dumps({"cwd": str(codex_home)}), capture_output=True, text=True, timeout=30,
                         env={**os.environ, "AITEAM_API_URL": f"http://127.0.0.1:{port}"})
    assert run.returncode == 0, run.stderr


def test_uninstall_after_the_hooks_ran_takes_their_bytecode_and_names_anything_else(adapter, capsys) -> None:
    """Codex runs the hooks with Python, which leaves __pycache__ in the version folder: it goes with it."""
    module, codex_home, run = adapter
    _run_bootstrap(codex_home, module)
    cache = _running(module, codex_home) / "__pycache__"
    [compiled] = cache.glob("hook_core.*.pyc")
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    assert not os.path.lexists(compiled) and not os.path.lexists(_observer(module, codex_home))
    assert run("install") == 0  # again, with something of the user's next to the cache
    _run_bootstrap(codex_home, module)
    [compiled] = cache.glob("hook_core.*.pyc")
    mine = cache / "my_tool.cpython-312.pyc"
    mine.write_bytes(MINE)
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    assert not os.path.lexists(compiled) and mine.read_bytes() == MINE
    assert f"  {mine}（回执里没有它" in capsys.readouterr().out


def test_uninstall_keeps_a_linked_helper_and_goes_on(adapter, tmp_path, capsys) -> None:
    module, codex_home, run = adapter
    helper = codex_home / "bin" / "aiteam-http-headers.py"
    mine = tmp_path / "my-helper.py"
    mine.write_bytes(helper.read_bytes())
    helper.unlink()
    helper.symlink_to(mine)
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    out = capsys.readouterr().out
    assert helper.is_symlink() and str(helper) in out and str(mine) in out
    assert not os.path.lexists(_observer(module, codex_home) / module.META_NAME)


def _link_aside(path: Path, elsewhere: Path, content: bytes) -> None:
    """Move ``path`` out to ``elsewhere`` (with ``content``) and leave the user's link in its place."""
    elsewhere.write_bytes(content)
    path.unlink()
    path.symlink_to(elsewhere)


def _transaction_file(module, codex_home: Path, which: str) -> Path:
    return {"hooks.json": codex_home / "hooks.json", "config.toml": codex_home / "config.toml",
            "receipt": _observer(module, codex_home) / module.META_NAME}[which]


def _behind(which: str, content: bytes) -> bytes:
    """``content`` changed so that an update has to write the file again."""
    if which == "hooks.json":
        return b'{"hooks": {}}\n'
    if which == "receipt":
        receipt = json.loads(content)
        receipt["aiteam_version"] = "0.0.0"
        return json.dumps(receipt).encode()
    return b"".join(line for line in content.splitlines(keepends=True) if not line.startswith(b"startup_timeout_sec"))


@pytest.mark.parametrize("which", ["hooks.json", "receipt", "config.toml"])
def test_a_linked_transaction_file_is_read_through_and_never_written(adapter, tmp_path, which) -> None:
    """Design §10.4 B, the general rule: reads may follow a link, writes never do.

    Through the user's link the update reads the file; with nothing to change there it
    goes on and leaves the link alone. When it would have to write there, the whole
    transaction is refused, naming the link and where it points.
    """
    module, codex_home, run = adapter
    path = _transaction_file(module, codex_home, which)
    elsewhere = tmp_path / f"elsewhere-{path.name}"
    current = path.read_bytes()
    _link_aside(path, elsewhere, current)
    assert run("update", "--no-migrate-data") == 0
    assert path.is_symlink() and elsewhere.read_bytes() == current
    elsewhere.write_bytes(_behind(which, current))
    with pytest.raises(RuntimeError) as refused:
        run("update", "--no-migrate-data")
    assert f"{path} -> {elsewhere}" in str(refused.value)
    assert path.is_symlink() and elsewhere.read_bytes() == _behind(which, current)


def test_install_into_a_linked_hooks_json_hands_over_the_registration_to_add(adapter, tmp_path) -> None:
    module, codex_home, run = adapter
    path = codex_home / "hooks.json"
    _link_aside(path, tmp_path / "dotfiles-hooks.json", b'{"hooks": {}}\n')
    with pytest.raises(RuntimeError) as refused:
        run("update", "--no-migrate-data")
    message = str(refused.value)
    manual = json.loads(message[message.index("{"):])
    assert str(_observer(module, codex_home)) in json.dumps(manual) and manual["hooks"]


@pytest.mark.parametrize("registered", [True, False], ids=["complete", "missing"])
def test_status_reads_a_linked_hooks_json_and_fails_only_when_the_registration_is_missing(
        adapter, tmp_path, capsys, registered) -> None:
    module, codex_home, _run = adapter
    path = codex_home / "hooks.json"
    _link_aside(path, tmp_path / "dotfiles-hooks.json", path.read_bytes() if registered else b'{"hooks": {}}\n')
    capsys.readouterr()
    assert module.status(ROOT, codex_home, Path(sys.executable)) == (0 if registered else 1)
    out = capsys.readouterr().out
    assert "注册文件是你的链接" in out and "OS 只读不改写" in out
    assert ("手动把下面这些事件整段换成这样" in out and str(_observer(module, codex_home)) in out) is not registered


def test_uninstall_reads_a_linked_receipt_and_keeps_the_link(adapter, tmp_path, capsys) -> None:
    """The receipt is read through the user's link and proves the copies; the link itself stays, listed."""
    module, codex_home, run = adapter
    receipt = _observer(module, codex_home) / module.META_NAME
    _link_aside(receipt, tmp_path / "dotfiles-receipt.json", receipt.read_bytes())
    capsys.readouterr()
    assert run("uninstall", "--apply") == 0
    out = capsys.readouterr().out
    assert not os.path.lexists(_observer(module, codex_home) / "send_event_codex.py")
    assert not os.path.lexists(_observer(module, codex_home) / "versions")
    assert receipt.is_symlink() and f"  {receipt}（在你的链接处" in out
    assert module.OBSERVER_DIRNAME not in (codex_home / "hooks.json").read_text("utf-8")


def test_uninstall_refuses_to_withdraw_a_registration_from_a_linked_hooks_json(adapter, tmp_path) -> None:
    module, codex_home, run = adapter
    path = codex_home / "hooks.json"
    elsewhere = tmp_path / "dotfiles-hooks.json"
    content = path.read_bytes()
    _link_aside(path, elsewhere, content)
    with pytest.raises(RuntimeError) as refused:
        run("uninstall", "--apply")
    assert f"{path} -> {elsewhere}" in str(refused.value) and "手动" in str(refused.value)
    assert str(_observer(module, codex_home)) in str(refused.value)
    assert elsewhere.read_bytes() == content and (_running(module, codex_home) / "hook_core.py").is_file()
    assert (_observer(module, codex_home) / "send_event_codex.py").read_bytes() == STUB


def test_status_reports_a_registered_script_behind_a_dangling_link(adapter, tmp_path, capsys) -> None:
    """The user's link is left alone, but Codex fails on every call of that hook: a problem, with what to do."""
    module, codex_home, _run = adapter
    script = _observer(module, codex_home) / "session_bootstrap_codex.py"
    script.unlink()
    script.symlink_to(tmp_path / "gone.py")
    capsys.readouterr()
    assert module.status(ROOT, codex_home, Path(sys.executable)) == 1
    out = capsys.readouterr().out
    assert f"注册的 hook 指向你的链接 {script} -> {tmp_path / 'gone.py'}，目标不存在" in out
    assert script.is_symlink() and not script.exists()  # never deleted or rewritten


def test_e13_reads_a_linked_receipt_through_the_link(adapter, tmp_path) -> None:
    module, codex_home, _run = adapter
    receipt = _observer(module, codex_home) / module.META_NAME
    _link_aside(receipt, tmp_path / "dotfiles-receipt.json", receipt.read_bytes())
    assert _e13(codex_home) == {}
    (codex_home / "agents" / "builder.toml").write_bytes(MINE)  # recorded in the receipt read through the link
    assert _e13(codex_home) == {"modified": 1}


# ---------------------------------------------------------------------------
# Ownership and registration (design §10.4 B, the table "Codex 归属与注册"): the receipt
# alone proves a copy is the adapter's (an unusable receipt is none); the registration is
# recognised by the OS's command signature, and withdrawing it never needs a receipt.
# Each row is one situation; the cells below are generated from it.
# ---------------------------------------------------------------------------

# id -> (update: "ok" | "refused" | None, status exit or None, uninstall keeps the hook copies or None)
OWNERSHIP = {
    "receipt-ok": ("ok", 0, False),
    "receipt-absent-same-bytes": ("refused", 0, True),
    "receipt-corrupt-same-bytes": ("refused", 0, True),
    "receipt-malformed-same-bytes": ("refused", 0, True),
    "receipt-unreadable-same-bytes": ("refused", 0, True),
    "receipt-absent-copies-missing": ("ok", 1, None),
    "registration-retired-name": (None, None, True),
    "registration-empty-events-linked": (None, None, False),
    "registration-empty-events-plain": (None, None, False),
}


def _own(module, codex_home: Path, tmp_path: Path, row: str) -> dict:
    """Put the install into ``row``'s situation; returns what the cells check afterwards."""
    observer = _observer(module, codex_home)
    receipt, hooks = observer / module.META_NAME, codex_home / "hooks.json"
    # The rows are about root copies only a receipt can prove: the flat layout an older adapter left
    # (an entry stub proves itself by the stub ledger: test_uninstall_without_a_receipt_still_removes_...).
    copies = _flatten(module, codex_home)
    if row.startswith("receipt-absent"):
        receipt.unlink()
    elif row == "receipt-corrupt-same-bytes":
        receipt.write_bytes(b'{"schema":')
    elif row == "receipt-malformed-same-bytes":
        document = json.loads(receipt.read_bytes())
        document["files"] = ["../escape.py"]
        receipt.write_text(json.dumps(document), encoding="utf-8")
    elif row == "receipt-unreadable-same-bytes":
        receipt.chmod(0)
    if row == "receipt-absent-copies-missing":  # only the registration and the config entry are left
        for path in [*copies, codex_home / "bin" / "aiteam-http-headers.py"]:
            path.unlink()
    document = json.loads(hooks.read_bytes())
    if row == "registration-retired-name":  # an older release's hook, still registered, no receipt left
        receipt.unlink()
        retired = observer / "retired_hook_codex.py"
        retired.write_bytes(OLD)
        copies.append(retired)
        document["hooks"].setdefault("Stop", []).append(
            {"hooks": [{"type": "command", "command": f"{sys.executable} {retired}"}]})
        hooks.write_text(json.dumps(document), encoding="utf-8")
    elif row == "registration-empty-events-linked":  # the user's own hooks.json: no OS registration, empty events
        linked = tmp_path / "dotfiles-hooks.json"
        _link_aside(hooks, linked, b'{"hooks": {"SessionStart": [], "Stop": []}}\n')
    elif row == "registration-empty-events-plain":
        document["hooks"]["Notification"] = []
        hooks.write_text(json.dumps(document), encoding="utf-8")
    return {"receipt": receipt, "receipt_bytes": receipt.read_bytes() if row != "receipt-unreadable-same-bytes"
            and receipt.is_file() else None, "copies": copies, "hooks": hooks,
            "hooks_bytes": hooks.read_bytes()}


def _ownership_cells() -> list:
    cells = []
    for row, expected in OWNERSHIP.items():
        for entry, outcome in zip(("update", "status", "uninstall"), expected):
            if outcome is not None:
                cells.append(pytest.param(row, entry, outcome, id=f"{row}-{entry}"))
    return cells


@pytest.mark.parametrize(("row", "entry", "outcome"), _ownership_cells())
def test_ownership_and_registration_rows(adapter, tmp_path, capsys, row, entry, outcome) -> None:
    module, codex_home, run = adapter
    seen = _own(module, codex_home, tmp_path, row)
    capsys.readouterr()
    try:
        if entry == "update":
            if outcome == "refused":  # the hook transaction itself refuses (hooks only: the MCP helper aside)
                with pytest.raises(RuntimeError, match="回执|无法判定") as refused:
                    run("update", "--no-migrate-data", "--hooks-only")
                assert str(_observer(module, codex_home)) in str(refused.value)
                assert not row.startswith("receipt-absent") or not os.path.lexists(seen["receipt"])  # not claimed
                if seen["receipt_bytes"] is not None:
                    assert seen["receipt"].read_bytes() == seen["receipt_bytes"]
            else:
                assert run("update", "--no-migrate-data") == 0
                assert json.loads(seen["receipt"].read_bytes())["sha256"]  # what it wrote, it records
        elif entry == "status":
            assert module.status(ROOT, codex_home, Path(sys.executable)) == outcome
            if row.startswith(("receipt-corrupt", "receipt-malformed", "receipt-unreadable")):
                assert "按没有回执处理" in capsys.readouterr().err
        else:
            assert run("uninstall", "--apply") == 0
            out = capsys.readouterr().out
            hooks = seen["hooks"]
            if row == "registration-empty-events-linked":
                assert hooks.is_symlink() and hooks.read_bytes() == seen["hooks_bytes"]
            else:
                assert module.OBSERVER_DIRNAME not in hooks.read_text("utf-8")  # withdrawn by signature
            if row == "registration-empty-events-plain":
                assert json.loads(hooks.read_bytes())["hooks"]["Notification"] == []  # the user's empty event stays
            for path in seen["copies"]:
                assert os.path.lexists(path) is outcome
                if outcome:
                    assert str(path) in out
    finally:
        if seen["receipt"].is_file():
            seen["receipt"].chmod(0o644)


def test_the_ownership_table_in_the_design_doc_has_exactly_these_rows() -> None:
    import re

    doc = (ROOT / "docs" / "agent-templates-v2-design.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| `((?:receipt|registration)-[a-z-]+)` \|", doc, re.MULTILINE)) == set(OWNERSHIP)


def _i28_roles(capsys, codex_home: Path) -> tuple[str, str]:
    """(I28's role line, the rest of its output) for ``codex_home`` against this tree."""
    spec = importlib.util.spec_from_file_location("i28_matrix", ROOT / "scripts" / "check_codex_installed_hooks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up by name
    spec.loader.exec_module(module)
    capsys.readouterr()
    module.main(["--codex-home", str(codex_home), "--repo-root", str(ROOT)])
    out = capsys.readouterr().out
    return next(line for line in out.splitlines() if line.startswith("角色文件")), out


# The adapter, E13 and I28 read one receipt with one rule (``codex_receipt.parse``): a receipt any of
# them would have taken differently before (an unknown schema, role tables that overlap, an empty file
# list) is no receipt to all three. The adapter's status proves no copy the adapter's; E13 has no data;
# I28 compares no role file as the adapter's (every shipped role is source-only).
@pytest.mark.parametrize("damage", ["schema", "overlapping-roles", "no-files"])
def test_a_bad_receipt_means_no_receipt_to_the_adapter_e13_and_i28_alike(adapter, capsys, damage) -> None:
    from aiteam.services.notices.detectors import NoDataError
    from aiteam.services.notices.detectors import codex_copies as copies

    module, codex_home, _run = adapter
    roles = sorted(path.name for path in (ROOT / "plugin" / "harness" / "codex" / "agents").glob("*.toml"))
    intact, _out = _i28_roles(capsys, codex_home)
    assert roles and all(f"{name} 同源" in intact for name in roles)  # the receipt names them: compared
    receipt = _observer(module, codex_home) / module.META_NAME
    document = json.loads(receipt.read_bytes())
    if damage == "schema":
        document["schema"] = 2
    elif damage == "overlapping-roles":
        document["retired_agents"] = dict(document["agents"])
    else:
        document["files"], document["sha256"] = [], {}
    receipt.write_text(json.dumps(document), encoding="utf-8")
    capsys.readouterr()
    assert module.status(ROOT, codex_home, Path(sys.executable)) == 0
    out, err = capsys.readouterr()
    # Nothing is proven the adapter's by the receipt: every role is the user's. The entry stubs prove
    # themselves by the stub ledger (design §3.3), so they still count as the stubs it ships.
    entries = len(module._surface(ROOT).CODEX_HOOK_SCRIPTS)
    assert "按没有回执处理" in err and f"用户的 {len(roles)}（保留）" in out
    assert f"是在发的桩 {entries}/{entries}" in out
    copies._receipt_at.cache_clear()
    with pytest.raises(NoDataError):
        copies.CodexCopiesDetector()._inspect()
    with pytest.raises(NoDataError):
        copies.read_receipt(codex_home)
    damaged, out = _i28_roles(capsys, codex_home)
    assert all(f"{name} 仅源侧" in damaged for name in roles)  # nothing proven the adapter's
    assert "按没有回执处理" in out and str(receipt) in out
