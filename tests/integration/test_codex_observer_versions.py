"""L10 (docs/atomic-install-design.md §6.1): the Codex observer folder under version folders, in real processes.

Every adapter run is ``sys.executable scripts/codex_adapter.py`` in its own process, with
HOME and CODEX_HOME in tmp_path and the API pointed at a local port nothing listens on;
the real ``~/.codex`` and port 8000 are never touched.

* An observer folder installed flat by the v1.17.1 adapter (the release tree exported
  with ``git archive``) is upgraded in place: hooks.json stays byte for byte (so Codex
  asks for no new trust), the entries become stubs, the files the old receipt proved
  become the legacy version, and every registered handler, run as Codex runs it, exits 0
  with every module it loaded from the version folder CURRENT names.
* One transaction file at a link or unreadable refuses the whole update: nothing on disk
  changes.
* Uninstall leaves only what the rules keep, and names each of it.
* The writes follow §3.5: the version folder, then CURRENT, then the flat entries turned
  into stubs, then the receipt.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "scripts" / "codex_adapter.py"
OLD_RELEASE = "v1.17.1"
OBSERVER = "ai-team-os-observer"
RECEIPT = ".aiteam-codex-install.json"
STUB = (ROOT / "src" / "aiteam" / "hooks" / "entry_stub.py").read_bytes()
# Loaded into every hook process run below (PYTHONPATH): at exit it writes where each loaded module came from.
PROBE = '''
import atexit, json, os, sys
_out = os.environ.get("AITEAM_L10_PROBE")
if _out:
    def _aiteam_l10_dump():
        files = sorted({os.path.realpath(f) for m in list(sys.modules.values())
                        if isinstance(f := getattr(m, "__file__", None), str)})
        with open(_out, "w", encoding="utf-8") as stream:
            json.dump(files, stream)
    atexit.register(_aiteam_l10_dump)
    # Hooks that end through hook_core.run_and_exit skip atexit: record before os._exit too.
    _os_exit = os._exit
    def _aiteam_l10_exit(status):
        _aiteam_l10_dump()
        _os_exit(status)
    os._exit = _aiteam_l10_exit
'''


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    """The v1.17.1 release tree (its adapter, package and Codex harness), exported from the local tag."""
    tag = subprocess.run(["git", "rev-parse", f"{OLD_RELEASE}^{{commit}}"], cwd=ROOT, capture_output=True, text=True)
    if tag.returncode:
        pytest.skip(f"the upgrade from a published flat install needs the local {OLD_RELEASE} Git tag")
    archive = subprocess.run(["git", "archive", tag.stdout.strip(), "scripts", "src/aiteam", "plugin/harness/codex",
                              "pyproject.toml"], cwd=ROOT, capture_output=True, check=True).stdout
    tree = tmp_path_factory.mktemp("published-v1.17.1")
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(tree, filter="data")
    return tree


@pytest.fixture
def box(tmp_path):
    """HOME, CODEX_HOME and a closed API port, all below tmp_path; no inherited credentials or proxies."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    home = tmp_path / "home"
    home.mkdir()
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
    env.update(HOME=str(home), CODEX_HOME=str(home / ".codex"), AITEAM_API_URL=f"http://127.0.0.1:{port}",
               AITEAM_DB_PATH=str(tmp_path / "isolated.db"), NO_PROXY="127.0.0.1,localhost")
    return {"tmp": tmp_path, "codex": home / ".codex", "observer": home / ".codex" / "hooks" / OBSERVER, "env": env}


def run_adapter(box, tree: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(tree / "scripts" / "codex_adapter.py"), *args,
                           "--codex-home", str(box["codex"])],
                          env=box["env"], cwd=box["tmp"], capture_output=True, text=True, timeout=60)


def install(box, tree: Path, source: Path | None = None) -> None:
    result = run_adapter(box, tree, "install", "--repo-root", str(source or tree), "--python", sys.executable,
                         "--hooks-only")
    assert result.returncode == 0, result.stderr


def source_copy(tmp_path: Path) -> Path:
    """A copy of this checkout's Codex source tree to install from and change (the update compares with it)."""
    source = tmp_path / "source"
    shutil.copytree(ROOT / "plugin/harness/codex", source / "plugin/harness/codex",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(ROOT / "pyproject.toml", source / "pyproject.toml")
    return source


def change(source: Path, name: str = "hook_core.py") -> None:
    path = source / "plugin/harness/codex/hooks" / name
    path.write_bytes(path.read_bytes() + b"\n# a new release\n")


def running(observer: Path) -> Path:
    return observer / "versions" / (observer / "CURRENT").read_text().strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(root: Path) -> dict:
    """Every path below ``root`` (folders and links included) with what it is; an unreadable file by its inode."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            found[path] = ("link", os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            found[path] = ("dir", mode)
        elif os.access(path, os.R_OK):
            found[path] = ("file", mode, sha256(path.read_bytes()), info.st_ino)
        else:
            found[path] = ("unreadable", mode, info.st_size, info.st_mtime_ns, info.st_ino)
    return found


def trigger_every_handler(box) -> list[list[str]]:
    """Run each registered handler as Codex does (its command line, a JSON payload on stdin); the module files
    each process had loaded when it exited."""
    probe = box["tmp"] / "probe"
    probe.mkdir(exist_ok=True)
    (probe / "sitecustomize.py").write_text(PROBE, encoding="utf-8")
    loaded = []
    document = json.loads((box["codex"] / "hooks.json").read_text())
    for event, groups in document["hooks"].items():
        for number, handler in enumerate(handler for group in groups for handler in group["hooks"]):
            out = probe / f"{event}-{number}.json"
            payload = {"hook_event_name": event, "session_id": "l10-session", "cwd": str(box["tmp"]),
                       "tool_name": "exec_command", "tool_input": {"cmd": "true"}, "prompt": "hello",
                       "source": "startup", "transcript_path": None}
            result = subprocess.run(shlex.split(handler["command"]), input=json.dumps(payload), text=True,
                                    capture_output=True, timeout=30, cwd=box["tmp"],
                                    env={**box["env"], "PYTHONPATH": str(probe), "AITEAM_L10_PROBE": str(out)})
            assert result.returncode == 0, (event, handler["command"], result.stderr)
            loaded.append(json.loads(out.read_text()))
    return loaded


def test_a_flat_v1_17_1_observer_upgrades_in_place_and_every_handler_runs_one_version(box, old_tree):
    observer, codex = box["observer"], box["codex"]
    install(box, old_tree)
    assert (observer / "hook_core.py").is_file() and not (observer / "CURRENT").exists(), "v1.17.1 installs flat"
    old_receipt = json.loads((observer / RECEIPT).read_text())
    proven = {name: old_receipt["sha256"][name] for name in old_receipt["files"]}
    assert "hook_core.py" in proven and len(proven) > len(old_receipt["files"]) // 2
    mine = observer / "my_notes.txt"
    mine.write_bytes(b"the user's own\n")
    registration = (codex / "hooks.json").read_bytes()

    updated = run_adapter(box, ROOT, "update", "--no-migrate-data")
    assert updated.returncode == 0, updated.stderr

    # The registration is byte for byte the same: Codex keys its trust on the command, so none is asked again.
    assert (codex / "hooks.json").read_bytes() == registration
    entries = sorted({Path(shlex.split(handler["command"])[1]).name
                      for groups in json.loads(registration)["hooks"].values()
                      for group in groups for handler in group["hooks"]})
    assert entries and all((observer / name).read_bytes() == STUB for name in entries)
    current = running(observer)
    [legacy] = [folder for folder in (observer / "versions").iterdir() if "-legacy-" in folder.name]
    manifest = json.loads((legacy / ".manifest.json").read_text())
    assert {name: manifest["files"].get(name) for name in proven} == proven, "every file the receipt proved"
    assert all(sha256((legacy / name).read_bytes()) == digest for name, digest in proven.items())
    receipt = json.loads((observer / RECEIPT).read_text())
    assert receipt["hook_version"] == current.name and receipt["previous_hook_version"] == legacy.name
    assert mine.read_bytes() == b"the user's own\n"

    observer_real, current_real = os.path.realpath(observer), os.path.realpath(current)
    loaded = trigger_every_handler(box)
    for files in loaded:
        local = [file for file in files if file.startswith(observer_real + os.sep)]
        assert local and all(file.startswith(current_real + os.sep) for file in local), local
    assert any(os.path.join(current_real, "hook_core.py") in files for files in loaded), "hook_core from CURRENT"


TRANSACTION_DAMAGE = ["entry-stub-linked", "entry-stub-unreadable", "receipt-linked", "receipt-unreadable",
                      "current-linked", "current-unreadable", "versions-linked", "hooks-json-unreadable"]


def _damage(box, case: str) -> Path:
    """Put one file of the update's transaction at the user's link, or make it unreadable; returns its path."""
    observer = box["observer"]
    path = {"entry-stub": observer / "send_event_codex.py", "receipt": observer / RECEIPT,
            "current": observer / "CURRENT", "versions": observer / "versions",
            "hooks-json": box["codex"] / "hooks.json"}[case.rsplit("-", 1)[0]]
    if case.endswith("unreadable"):
        path.chmod(0)
        return path
    elsewhere = box["tmp"] / f"elsewhere-{path.name}"
    if path.is_dir():
        shutil.copytree(path, elsewhere)
        shutil.rmtree(path)
        path.symlink_to(elsewhere, target_is_directory=True)
    else:
        shutil.copy2(path, elsewhere)
        if case == "entry-stub-linked":  # a link to the very bytes to write needs no write: read through, kept
            elsewhere.write_bytes(b"# the user's own hook\n")
        path.unlink()
        path.symlink_to(elsewhere)
    return path


@pytest.mark.parametrize("case", TRANSACTION_DAMAGE)
def test_a_linked_or_unreadable_transaction_file_refuses_the_whole_update(box, case):
    source = source_copy(box["tmp"])
    install(box, ROOT, source)
    change(source)  # the update has a new version folder, CURRENT and the receipt to write
    damaged = _damage(box, case)
    before = snapshot(box["tmp"])
    try:
        refused = run_adapter(box, ROOT, "update", "--repo-root", str(source), "--no-migrate-data")
        assert refused.returncode != 0
        assert str(damaged) in refused.stderr and "整批未写入" in refused.stderr, refused.stderr
        words = ("无法判定", "cannot be read") if case.endswith("unreadable") else ("符号链接", "your own link")
        assert any(word in refused.stderr for word in words), refused.stderr  # the adapter's or the version store's
        assert snapshot(box["tmp"]) == before
    finally:
        if case.endswith("unreadable"):
            damaged.chmod(0o644)


def _kept(out: str) -> set[Path]:
    """The paths uninstall lists at the end as left behind (``  <path>（why）``)."""
    section = out[out.index("保留下来的文件"):]
    return {Path(line[2:line.index("（")]) for line in section.splitlines() if line.startswith("  ") and "（" in line}


def test_uninstall_leaves_only_what_the_rules_keep_and_names_each(box):
    observer = box["observer"]
    source = source_copy(box["tmp"])
    install(box, ROOT, source)
    change(source)
    assert run_adapter(box, ROOT, "update", "--repo-root", str(source), "--no-migrate-data").returncode == 0
    current = running(observer)
    [previous] = [folder for folder in (observer / "versions").iterdir() if folder != current]
    edited_stub = observer / "channel_unread_codex.py"
    edited_stub.write_bytes(STUB + b"# the user's edit\n")
    (previous / "hook_core.py").write_bytes(b"# edited inside a version folder\n")
    (observer / "my_notes.txt").write_bytes(b"mine\n")
    (current / "mine.py").write_bytes(b"# the user's file in a version folder\n")
    os_files = [observer / "CURRENT", observer / RECEIPT, observer / "send_event_codex.py",
                *(current / name for name in json.loads((current / ".manifest.json").read_text())["files"])]

    result = run_adapter(box, ROOT, "uninstall", "--repo-root", str(source), "--apply")
    assert result.returncode == 0, result.stderr
    assert OBSERVER not in (box["codex"] / "hooks.json").read_text()
    assert not any(os.path.lexists(path) for path in os_files)
    named = _kept(result.stdout)
    left = [path for path in observer.rglob("*") if not path.is_dir()]
    assert left and all(path in named or any(parent in named for parent in path.parents) for path in left), (
        left, named)
    assert {edited_stub, previous, observer / "my_notes.txt", current / "mine.py"} <= named


def test_uninstall_of_a_flat_v1_17_1_install_removes_every_file_its_receipt_proves(box, old_tree):
    observer = box["observer"]
    install(box, old_tree)
    (observer / "my_notes.txt").write_bytes(b"mine\n")
    result = run_adapter(box, ROOT, "uninstall", "--repo-root", str(ROOT), "--apply")
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in observer.iterdir()) == ["my_notes.txt"]
    assert _kept(result.stdout) == {observer / "my_notes.txt"}


# ---------------------------------------------------------------------------
# The order of one transaction's writes (design §3.5)
# ---------------------------------------------------------------------------


def _recorded_update(box, monkeypatch, *args: str) -> list[Path]:
    """Run ``update`` in this process with every write recorded (the adapter's and the version store's switch,
    both through its managed_paths); the paths in the order written."""
    monkeypatch.setenv("HOME", box["env"]["HOME"])
    monkeypatch.setenv("CODEX_HOME", str(box["codex"]))
    spec = importlib.util.spec_from_file_location("codex_adapter_l10_order", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    written, original = [], module._managed.write_bytes

    def record(root, path, content, *, mode=None):
        original(root, path, content, mode=mode)
        written.append(path)

    monkeypatch.setattr(module._managed, "write_bytes", record)
    assert module.main(["update", "--codex-home", str(box["codex"]), "--no-migrate-data", *args]) == 0
    return written


def _assert_switch_order(written: list[Path], observer: Path) -> None:
    position = {path: index for index, path in enumerate(written)}
    versions = [path for path in written if (observer / "versions") in path.parents]
    switch = position[observer / "CURRENT"]
    assert versions and max(position[path] for path in versions) < switch, "the version folder, then CURRENT"
    for folder in {path.parent for path in versions}:  # each folder's manifest first
        assert min(position[path] for path in versions if path.parent == folder) == position[folder / ".manifest.json"]
    assert position[observer / RECEIPT] > switch, "the receipt after the switch"


def test_an_update_writes_the_version_folder_then_current_then_the_receipt(box, monkeypatch):
    source = source_copy(box["tmp"])
    install(box, ROOT, source)
    change(source)
    written = _recorded_update(box, monkeypatch, "--repo-root", str(source))
    _assert_switch_order(written, box["observer"])


def test_a_flat_install_turns_its_entries_into_stubs_only_after_the_switch(box, old_tree, monkeypatch):
    observer = box["observer"]
    install(box, old_tree)
    written = _recorded_update(box, monkeypatch, "--repo-root", str(ROOT))
    _assert_switch_order(written, observer)
    entries = [path for path in written if path.parent == observer and path.suffix == ".py"]
    assert entries and min(written.index(path) for path in entries) > written.index(observer / "CURRENT")
    assert entries[-1].name == "session_bootstrap_codex.py"  # an older entry may still load it as a module
    assert max(written.index(path) for path in entries) < written.index(observer / RECEIPT)


def _retire(source: Path, entry: str = "channel_unread_codex.py") -> None:
    """The next release no longer ships ``entry``: its row leaves the surface (the file stays in the tree)."""
    surface = source / "plugin/harness/codex/surface.py"
    text = surface.read_text(encoding="utf-8")
    row = '''    ("UserPromptSubmit", "", KIND_TAKEOVER, [
        ("channel_unread_codex.py", "leader-codex", 3, 0),
    ]),
'''
    assert entry == "channel_unread_codex.py" and text.count(row) == 1
    surface.write_text(text.replace(row, ""), encoding="utf-8")


def test_an_entry_retired_while_a_flat_install_migrates_keeps_a_stub_as_long_as_it_is_registered(box, old_tree):
    """A flat install migrating and an entry retiring in one update (design D2): the retired entry, still
    registered (Codex withdraws a registration only at uninstall), becomes a stub that runs nothing; once
    the legacy version is pruned no registered command names a missing script (that exits 2)."""
    observer = box["observer"]
    install(box, old_tree)
    retired = observer / "channel_unread_codex.py"
    assert retired.is_file() and retired.read_bytes() != STUB, "v1.17.1 installs the entry flat"
    source = source_copy(box["tmp"])
    _retire(source)
    first = run_adapter(box, ROOT, "update", "--repo-root", str(source), "--no-migrate-data")
    assert first.returncode == 0, first.stderr
    assert "channel_unread_codex.py" in (box["codex"] / "hooks.json").read_text(), "still registered"
    assert retired.read_bytes() == STUB, "the retired entry runs the stub, not the old flat file"
    trigger_every_handler(box)

    for folder in (observer / "versions").iterdir():  # a day later, one more release
        os.utime(folder, (0, 0))
    change(source)
    second = run_adapter(box, ROOT, "update", "--repo-root", str(source), "--no-migrate-data")
    assert second.returncode == 0, second.stderr
    assert not any("-legacy-" in folder.name for folder in (observer / "versions").iterdir()), "legacy pruned"
    assert retired.read_bytes() == STUB
    trigger_every_handler(box)  # every registered handler exits 0, the retired one included
