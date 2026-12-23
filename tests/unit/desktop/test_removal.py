"""User program cleanup against a stand-alone release and a temporary process table."""

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiteam.desktop import layout, resources
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    for name in (
        "HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP",
        "CLAUDE_CONFIG_DIR", "CODEX_HOME", "AITEAM_DATA_DIR",
    ):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "sandbox.db"))

    from aiteam.desktop import removal, removal_processes

    processes = []
    monkeypatch.setattr(removal_processes.psutil, "process_iter", lambda: iter(processes))
    mac_probe = removal_processes._mac_file_use
    monkeypatch.setattr(removal_processes, "_mac_file_use", lambda *_: False)
    monkeypatch.setattr(removal_processes, "first_windows_delete_blocker", lambda _: None)
    return SimpleNamespace(
        root=tmp_path / "desktop",
        seed=tmp_path / "release",
        removal=removal,
        processes=processes,
        mac_probe=mac_probe,
    )


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _link(name: Path, target: Path, *, directory=False) -> None:
    try:
        name.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("creating a symlink requires Windows developer mode")
        raise


def _native_bytes(build: str) -> bytes:
    target = layout.native_target()
    header = bytearray(128)
    if target.endswith("-apple-darwin"):
        header[:4] = b"\xcf\xfa\xed\xfe"
        arch = 0x0100000C if target.startswith("aarch64-") else 0x01000007
        header[4:8] = arch.to_bytes(4, "little")
        header[12:16] = (2).to_bytes(4, "little")
    elif target.endswith("-pc-windows-msvc"):
        header[:2] = b"MZ"
        header[60:64] = (64).to_bytes(4, "little")
        header[64:70] = b"PE\x00\x00\x64\x86"
        header[86:90] = b"\x02\x00\x0b\x02"
    else:
        header[:6] = b"\x7fELF\x02\x01"
        header[16:20] = b"\x03\x00\x3e\x00"
    return bytes(header) + build.encode()


def _release(seed: Path, build: str) -> Path:
    version = seed / "versions" / build
    for executable in [layout.interpreter(version), *(layout.executable(seed, entry) for entry in layout.ENTRIES)]:
        _write(executable, _native_bytes(build)).chmod(0o755)
    _write(seed / "CURRENT", (build + "\n").encode())
    _write(version / "dashboard/index.html", b'<script src="/assets/app.js"></script>')
    _write(version / "dashboard/assets/app.js", b"// release dashboard")
    _write(version / "materials/install.py", b"# release installer")
    _write(version / "python/lib/library.py", b"# release library")
    _write(version / "build.json", json.dumps({
        "schema": 1, "build_id": build, "target": layout.native_target(),
        "version": "1.0.0", "python_version": "3.12.9",
    }).encode())
    _write(version / "resources.json", json.dumps(resources.inventory(version)).encode())
    return version


def _install(sandbox, build="alpha") -> Path:
    _release(sandbox.seed, build)
    shutil.copytree(sandbox.seed, sandbox.root)
    return sandbox.root / "versions" / build


def test_unregistered_program_is_retained(sandbox):
    # An installation without an ownership receipt is left in place in both modes.
    version = _install(sandbox)
    for dry_run in (True, False):
        result = sandbox.removal.remove(sandbox.root, dry_run=dry_run)
        assert result["removed"] == 0
        assert result["kept"]
    assert (version / "build.json").is_file()
    assert layout.executable(sandbox.root, "aiteam").is_file()


def test_installed_tree_cannot_prove_its_own_files(sandbox):
    _install(sandbox)
    for options in ({}, {"seed": sandbox.root}):
        with pytest.raises(PackageError):
            sandbox.removal.capture(sandbox.root, "alpha", **options)
    assert sandbox.removal.remove(sandbox.root)["removed"] == 0


def test_preserves_data_changes_caches_and_files_present_before_capture(sandbox):
    version = _install(sandbox)
    changed = _write(version / "python/lib/library.py", b"my modification")
    extra = _write(version / "python/lib/user.py", b"user code")
    cache = _write(version / "python/lib/__pycache__/user.pyc", b"user runtime cache")
    db = _write(version / "python/lib/session.sqlite-wal", b"database data")
    profiles = _write(sandbox.root / "profiles/cc/receipt.json", b"independent profile")
    temp = _write(sandbox.root / "versions/.desktop-stage-recovery/note", b"unfinished work")
    lock = _write(sandbox.root / "program-change.lock", b"lock")
    launcher = _write(layout.executable(sandbox.root, "aiteam-host"), b"other launcher")

    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    sandbox.removal.capture(sandbox.root, "alpha")
    preview = sandbox.removal.remove(sandbox.root, dry_run=True)
    assert preview["removed"] == 0
    assert (version / "build.json").exists()

    retained = (changed, extra, cache, db, profiles, temp, lock, launcher)
    previous_bytes = {entry: entry.read_bytes() for entry in retained}
    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] > 0 and result["pending"] == []
    assert "versions/alpha/python/lib/library.py" in result["kept"]
    assert not (version / "build.json").exists()
    assert not layout.executable(sandbox.root, "aiteam").exists()
    assert {entry: entry.read_bytes() for entry in retained} == previous_bytes
    repeated = sandbox.removal.remove(sandbox.root)
    assert repeated["removed"] == 0
    assert repeated["kept"] == result["kept"]


def test_preserves_declared_nested_database_even_if_bytes_are_in_release(sandbox):
    version = _install(sandbox)
    database = version / "python/lib/library.py"
    sidecar = _write(database.with_name(database.name + "-wal"), b"write ahead log")
    retained = {"schema": 1, "data_dir": str(sandbox.root.parent / "data"),
                "database": str(database), "initialized": True, "executable": str(sandbox.seed / "shell")}
    installation = _write(sandbox.root / "installation.json", json.dumps(retained).encode())
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)

    result = sandbox.removal.remove(sandbox.root)
    assert not result["pending"]
    assert database.read_bytes() == b"# release library"
    assert sidecar.read_bytes() == b"write ahead log"
    assert json.loads(installation.read_bytes()) == retained
    assert not (version / "build.json").exists()


def test_cleans_both_versions_and_old_launchers_after_upgrade(sandbox):
    alpha = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    second_seed = sandbox.seed.with_name("second-release")
    beta = sandbox.root / "versions/beta"
    shutil.copytree(_release(second_seed, "beta"), beta)
    for entry in layout.ENTRIES:
        staged_launcher = layout.executable(beta / ".launchers", entry)
        staged_launcher.parent.mkdir(exist_ok=True)
        shutil.copy2(layout.executable(second_seed, entry), staged_launcher)
    shutil.copy2(layout.executable(second_seed, "aiteam"), layout.executable(sandbox.root, "aiteam"))
    _write(sandbox.root / "CURRENT", b"beta\n")
    _write(sandbox.root / "PREVIOUS", b"alpha\n")
    sandbox.removal.capture(sandbox.root, "beta", seed=second_seed)
    modified_pointer = _write(sandbox.root / "PREVIOUS", b"unknown\n")

    result = sandbox.removal.remove(sandbox.root)
    assert not result["pending"]
    assert not alpha.exists() and not beta.exists()
    assert all(not layout.executable(sandbox.root, entry).exists() for entry in layout.ENTRIES)
    assert not (sandbox.root / "CURRENT").exists()
    assert modified_pointer.read_bytes() == b"unknown\n"
    assert "PREVIOUS" in result["kept"]


@pytest.mark.parametrize(("name", "content", "keep"), [
    pytest.param("CURRENT", b"unknown\r\n", True, id="uncaptured-current"),
    pytest.param("CURRENT", b"alpha\r\n\r\n", True, id="current-with-extra-line"),
    pytest.param("PREVIOUS", b"alpha\r\n", True, id="modified-previous"),
    pytest.param("PREVIOUS", b"alpha\n", False, id="canonical-previous"),
])
def test_removal_requires_exact_windows_marker_bytes(sandbox, monkeypatch, name, content, keep):
    _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    marker = _write(sandbox.root / name, content)
    if os.name != "nt":
        monkeypatch.setattr(sandbox.removal, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))

    result = sandbox.removal.remove(sandbox.root)

    assert not result["pending"] and result["removed"] > 0
    if keep:
        assert name in result["kept"] and marker.read_bytes() == content
    else:
        assert name not in result["kept"] and not marker.exists()


class _Process:
    def __init__(self, path: Path):
        self.path = path

    def exe(self):
        return str(self.path)

    def cwd(self):
        return ""

    def open_files(self):
        return []


def test_installed_uninstaller_defers_without_hashing_the_program_twice(sandbox, monkeypatch):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    changed = _write(version / "python/lib/library.py", b"user edit")
    original = sandbox.removal._digest
    hashed = []

    def observe(anchor, path, before):
        hashed.append(path)
        return original(anchor, path, before)

    monkeypatch.setattr(sandbox.removal, "_digest", observe)
    with monkeypatch.context() as installed:
        installed.setattr(sys, "executable", str(layout.interpreter(version)))
        result = sandbox.removal.remove(sandbox.root)
        assert result["pending"] == ["."] and result["removed"] == 0
        assert not hashed
        preview = sandbox.removal.remove(sandbox.root, dry_run=True)
        assert preview["would_remove"] > 0 and changed in hashed
        assert "versions/alpha/python/lib/library.py" in preview["kept"]

    hashed.clear()
    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] > 0 and not result["pending"] and changed in hashed
    assert changed.read_bytes() == b"user edit"
    assert "versions/alpha/python/lib/library.py" in result["kept"]


def test_running_interpreter_keeps_program_until_a_later_explicit_retry(sandbox):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    sandbox.processes.append(_Process(layout.interpreter(version)))

    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] == 0 and result["pending"]
    assert "安装介质" in result["message"]
    preview = sandbox.removal.remove(sandbox.root, dry_run=True)
    assert preview["removed"] == 0 and preview["would_remove"] > 0
    assert (sandbox.root / "CURRENT").is_file()
    assert (version / "materials/install.py").is_file()
    assert layout.executable(sandbox.root, "aiteam-app").is_file()

    sandbox.processes.clear()
    assert sandbox.removal.remove(sandbox.root)["pending"] == []
    assert not version.exists()


def test_directory_and_leaf_links_are_preserved(sandbox):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    outside = sandbox.root.parent / "external"
    user_file = _write(outside / "library.py", b"# release library")
    folder = version / "python/lib"
    shutil.rmtree(folder)
    launcher = layout.executable(sandbox.root, "aiteam")
    launcher.unlink()

    _link(folder, outside, directory=True)
    _link(launcher, layout.executable(sandbox.seed, "aiteam"))

    result = sandbox.removal.remove(sandbox.root)
    assert not result["pending"]
    assert folder.is_symlink() and launcher.is_symlink()
    assert user_file.read_bytes() == b"# release library"
    assert "versions/alpha/python/lib" in result["kept"]


def test_interrupted_removal_can_continue_from_the_same_receipt(sandbox, monkeypatch):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    actual_unlink = managed_paths.unlink
    state = {"first": None}

    class PowerLoss(BaseException):
        pass

    def interrupt(*args, **kwargs):
        if state["first"] is not None:
            raise PowerLoss()
        actual_unlink(*args, **kwargs)
        state["first"] = args[1]

    with monkeypatch.context() as patch:
        patch.setattr(managed_paths, "unlink", interrupt)
        with pytest.raises(PowerLoss):
            sandbox.removal.remove(sandbox.root)

    assert state["first"] is not None and not state["first"].exists()
    assert sandbox.removal.remove(sandbox.root)["pending"] == []
    assert not version.exists()
    assert sandbox.removal.remove(sandbox.root)["removed"] == 0


def test_sharing_violation_can_be_retried_without_removing_pointers(sandbox, monkeypatch):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    actual_unlink = managed_paths.unlink
    held = version / "dashboard/index.html"

    def sharing_violation(anchor, target, **kwargs):
        if target == held:
            exc = PermissionError("in use")
            exc.winerror = 32
            raise exc
        actual_unlink(anchor, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(managed_paths, "unlink", sharing_violation)
        result = sandbox.removal.remove(sandbox.root)
    assert "versions/alpha/dashboard/index.html" in result["pending"]
    assert held.is_file()
    assert (sandbox.root / "CURRENT").is_file()
    assert layout.executable(sandbox.root, "aiteam-app").is_file()
    assert sandbox.removal.remove(sandbox.root)["pending"] == []
    assert not held.exists()


def test_retains_program_when_ownership_receipt_is_malformed(sandbox):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    receipt = sandbox.root / "program-ownership.json"
    document = json.loads(receipt.read_bytes())
    files = document["builds"]["alpha"]["files"]
    files["python/../../outside"] = files["python/lib/library.py"]
    receipt.write_text(json.dumps(document), encoding="utf-8")

    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] == 0
    assert result["kept"] == ["."]
    assert (version / "python/lib/library.py").read_bytes() == b"# release library"
    assert (sandbox.root / "CURRENT").is_file()


def test_copied_receipt_cannot_authorize_cleanup_in_another_program_root(sandbox, tmp_path):
    _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    clone = tmp_path / "different-program-root"
    shutil.copytree(sandbox.root, clone)

    result = sandbox.removal.remove(clone)
    assert result["removed"] == 0
    assert result["kept"] == ["."]
    assert layout.executable(clone, "aiteam-app").is_file()


def test_stage_can_be_published_then_cleanly_reinstalled_with_the_same_build(sandbox):
    _release(sandbox.seed, "alpha")
    stage = sandbox.root.parent / "unpublished"
    shutil.copytree(sandbox.seed, stage)
    (stage / "CURRENT").unlink()
    sandbox.removal.capture(stage, "alpha", seed=sandbox.seed)
    shutil.copy2(sandbox.seed / "CURRENT", stage / "CURRENT")
    stage.rename(sandbox.root)
    assert sandbox.removal.remove(sandbox.root)["removed"] > 0
    assert not (sandbox.root / "versions").exists()

    shutil.copytree(sandbox.seed, sandbox.root, dirs_exist_ok=True)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    assert layout.selected_version(sandbox.root).name == "alpha"
    assert sandbox.removal.remove(sandbox.root)["removed"] > 0


def test_defers_when_a_separate_interpreter_has_a_mapped_program_file(sandbox, tmp_path):
    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    process = _Process(tmp_path / "independent-interpreter")
    process.memory_maps = lambda: [SimpleNamespace(path=str(version / "python/lib/library.py"))]
    sandbox.processes.append(process)

    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] == 0
    assert result["pending"] == ["."]
    assert (sandbox.root / "CURRENT").is_file()


def test_defers_when_process_table_is_unavailable(sandbox, monkeypatch):
    from aiteam.desktop import removal_processes

    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)

    def unavailable():
        raise OSError("process table unavailable")

    monkeypatch.setattr(removal_processes.psutil, "process_iter", unavailable)
    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] == 0
    assert result["pending"] == ["."]
    assert (version / "build.json").is_file()


def test_raw_release_links_are_never_used_as_removal_authority(sandbox):
    seed_version = _release(sandbox.seed, "alpha")
    seed_link = seed_version / "python/lib/library-alias.py"
    _link(seed_link, Path("library.py"))
    shutil.copytree(sandbox.seed, sandbox.root, symlinks=True)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    installed_link = sandbox.root / seed_link.relative_to(sandbox.seed)

    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] > 0 and not result["pending"]
    assert installed_link.is_symlink()
    assert not installed_link.exists()
    assert seed_link.read_bytes() == b"# release library"


def test_macos_probe_matches_lsof_pids_without_opening_real_processes(sandbox, monkeypatch):
    from aiteam.desktop import removal_processes

    _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)

    def occupied(argv, **kwargs):
        assert argv[:3] == ["/usr/sbin/lsof", "-nP", "-Fp"]
        assert argv[3:5] == ["+D", str(sandbox.root / "versions")]
        assert str(layout.executable(sandbox.root, "aiteam-app")) in argv
        assert kwargs["env"] == {"LC_ALL": "C", "PATH": os.defpath, "HOME": str(Path.home())}
        return SimpleNamespace(stdout=b"p42\n", stderr=b"", returncode=0)

    with monkeypatch.context() as patch:
        patch.setattr(removal_processes.sys, "platform", "darwin")
        patch.setattr(removal_processes, "_mac_file_use", sandbox.mac_probe)
        patch.setattr(removal_processes.subprocess, "run", occupied)
        result = sandbox.removal.remove(sandbox.root)

    assert result["removed"] == 0
    assert result["pending"] == ["."]
    assert (sandbox.root / "CURRENT").is_file()


def _mount_warning(mount) -> str:
    return (f"lsof: WARNING: can't stat() hfs file system {mount}\n"
            "      Output information may be incomplete.\n"
            '      assuming "dev=100001c" from mount table\n')


@pytest.mark.skipif(os.name == "nt", reason="lsof names POSIX paths")
@pytest.mark.parametrize(("complaint", "in_use"), [
    (lambda base: _mount_warning("/private/var/folders/zz/T/D6A3.ioamount") + _mount_warning(f"{base}/other"), False),
    (lambda base: _mount_warning(f"{base}/versions-old"), False),
    (lambda base: _mount_warning(base), None),
    (lambda base: _mount_warning(f"{base}/versions"), None),
    (lambda base: _mount_warning(f"{base}/versions/alpha/image"), None),
    (lambda base: _mount_warning(f"{base}/bin"), None),
    (lambda base: _mount_warning("/Volumes/\\xe5\\xa4\\x96"), None),
    (lambda base: _mount_warning("/Volumes/a^Ib"), None),
    (lambda base: _mount_warning("/Volumes/other") + "lsof: can't read process 222\n", None),
    (lambda base: _mount_warning("/Volumes/other") + "      process 222 skipped\n", None),
], ids=["unrelated", "similar name", "around", "same", "inside", "around a launcher", "escaped bytes",
        "escaped control", "another complaint", "unknown detail"])
def test_macos_probe_ignores_only_warnings_of_unrelated_mounts(sandbox, tmp_path, monkeypatch, complaint, in_use):
    """lsof warns of every disk it cannot stat; one that holds nothing checked leaves its answer whole."""
    from aiteam.desktop import removal_processes

    real = tmp_path / "real"
    (real / "versions").mkdir(parents=True)
    (real / "bin").mkdir()
    (real / "bin/launcher").touch()
    linked = tmp_path / "linked"  # the mount table lists real paths, the install may be reached by another
    linked.symlink_to(real)
    answer = SimpleNamespace(stdout=b"", stderr=complaint(os.path.realpath(real)).encode(), returncode=1)
    monkeypatch.setattr(removal_processes.subprocess, "run", lambda *_, **__: answer)

    assert sandbox.mac_probe(linked / "versions", (linked / "bin/launcher",)) is in_use
    answer.stdout = b"p42\n"
    assert sandbox.mac_probe(linked / "versions", (linked / "bin/launcher",)) is True


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the macOS lsof supplied by the system")
def test_macos_lsof_distinguishes_an_open_release_member_from_an_idle_one(sandbox, tmp_path):
    versions = tmp_path / "test directory"
    versions.mkdir()
    member = versions / "member"
    member.write_bytes(b"fixture")
    launcher = tmp_path / "launcher"
    launcher.touch()
    assert sandbox.mac_probe(versions, (launcher,)) is False
    with member.open("rb"):
        assert sandbox.mac_probe(versions, (launcher,)) is True
    assert sandbox.mac_probe(versions, (launcher,)) is False


def test_windows_delete_sharing_probe_defers_before_removing_any_member(sandbox, monkeypatch):
    from aiteam.desktop import removal_processes

    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    held = version / "dashboard/index.html"

    def sharing_is_denied(candidates):
        assert held in candidates
        return held

    monkeypatch.setattr(removal_processes, "first_windows_delete_blocker", sharing_is_denied)
    result = sandbox.removal.remove(sandbox.root)
    assert result["removed"] == 0
    assert result["pending"] == ["versions/alpha/dashboard/index.html"]
    assert (version / "build.json").is_file()
    assert (sandbox.root / "CURRENT").is_file()
    assert layout.executable(sandbox.root, "aiteam-app").is_file()


def test_file_changed_during_cleanup_is_retained(sandbox, monkeypatch):
    from aiteam.desktop import removal_processes

    version = _install(sandbox)
    sandbox.removal.capture(sandbox.root, "alpha", seed=sandbox.seed)
    changed = version / "python/lib/library.py"

    def changed_during_probe(*_):
        _write(changed, b"my edit arrived after planning")
        return False

    monkeypatch.setattr(removal_processes, "program_in_use", changed_during_probe)
    result = sandbox.removal.remove(sandbox.root)
    assert not result["pending"]
    assert changed.read_bytes() == b"my edit arrived after planning"
    assert "versions/alpha/python/lib/library.py" in result["kept"]
