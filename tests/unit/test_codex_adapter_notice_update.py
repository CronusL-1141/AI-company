"""The notice update contract is stable, guarded and confined to a temporary HOME."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import copy_codex_adapter_scripts, python_launcher

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def adapter(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:49152")
    spec = importlib.util.spec_from_file_location("codex_adapter_notice", ROOT / "scripts/codex_adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def repo(tmp_path):
    """A temporary Git history; no project checkout, commit or install is touched."""
    repo = tmp_path / "source"
    subprocess.run(["git", "init", "--initial-branch=master", str(repo)], capture_output=True, check=True)
    # A synthetic empty commit makes real branch/detached/worktree checks possible
    # without committing any project content or running Git commit hooks.
    tree = _git(repo, "mktree", input="")
    commit = _git(repo, "-c", "user.name=Adapter fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false", "commit-tree", tree, input="Temporary adapter fixture\n")
    _git(repo, "update-ref", "refs/heads/master", commit)
    # Source fixtures are ignored, leaving the repository clean for upgrade.
    (repo / ".git/info/exclude").write_text("*\n!dirty.txt\n", encoding="utf-8")
    for relative in ("plugin/harness/codex", "src/aiteam/mcp"):
        shutil.copytree(ROOT / relative, repo / relative, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    copy_codex_adapter_scripts(ROOT, repo)
    shutil.copy2(ROOT / "pyproject.toml", repo / "pyproject.toml")
    return repo


def _git(repo, *args, input=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True,
                          text=True, check=True).stdout.strip()


def _is_git_read(command):
    return command[0] == "git" and command[3] in {"status", "rev-parse"}


def _files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _paths(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def _change_source(repo, name="channel_unread_codex.py"):
    path = repo / "plugin/harness/codex/hooks" / name
    path.write_bytes(path.read_bytes() + b"\n# new released content\n")


def _running(adapter, home):
    """The version folder CURRENT names (docs/atomic-install-design.md §3.2): where the real hook files are."""
    observer = home / "hooks" / adapter.OBSERVER_DIRNAME
    return observer / "versions" / (observer / "CURRENT").read_text().strip()


def _stub():
    return (ROOT / "src/aiteam/hooks/entry_stub.py").read_bytes()


def _retire_channel(repo):
    surface = repo / "plugin/harness/codex/surface.py"
    original = surface.read_text()
    changed = original.replace('        ("channel_unread_codex.py", "leader-codex", 3, 0),\n', "")
    assert changed != original
    surface.write_text(changed)
    source = repo / "plugin/harness/codex/hooks/channel_unread_codex.py"
    source.unlink()
    return original


@pytest.mark.parametrize("state", ["unchanged", "modified", "file-removed"],
                         ids=["retired-file", "retired-user-edit", "retired-declaration-only"])
def test_retired_distribution_stays_tracked_after_repeated_updates(adapter, repo, tmp_path, state):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    observer = home / "hooks" / adapter.OBSERVER_DIRNAME
    retired = observer / "channel_unread_codex.py"
    original_digest = hashlib.sha256(retired.read_bytes()).hexdigest()
    registration = (home / "hooks.json").read_bytes()
    if state == "modified":
        retired.write_bytes(retired.read_bytes() + b"\n# user edits must remain intact\n")
    elif state == "file-removed":
        retired.unlink()
    expected_bytes = retired.read_bytes() if retired.exists() else None
    _retire_channel(repo)

    preview = adapter.preview_update(repo, home)
    assert any("退役追踪" in warning and "不会删除" in warning for warning in preview["warnings"])
    assert all(item["path"] not in {str(retired), str(home / "hooks.json")} for item in preview["targets"])
    adapter.apply_update(repo, home, expected_preview=preview)
    first = adapter._receipt(observer)
    assert retired.name not in first["files"]
    assert first["retired_files"] == [retired.name]
    assert first["retired_sha256"] == {retired.name: original_digest}
    assert (home / "hooks.json").read_bytes() == registration
    assert (retired.read_bytes() if retired.exists() else None) == expected_bytes

    assert adapter.main(["update", "--repo-root", str(repo), "--codex-home", str(home)]) == 0
    assert adapter._receipt(observer) == first
    assert (home / "hooks.json").read_bytes() == registration
    assert (retired.read_bytes() if retired.exists() else None) == expected_bytes
    assert adapter.preview_update(repo, home)["nothing_to_do"] is True


@pytest.mark.parametrize("customized", [False, True], ids=["known-old-copy", "user-modified-old-copy"])
def test_reintroduced_distribution_uses_retired_digest_without_weakening_user_edit_guard(
    adapter, repo, tmp_path, customized,
):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    observer = home / "hooks" / adapter.OBSERVER_DIRNAME
    retired = observer / "channel_unread_codex.py"
    original = retired.read_bytes()
    surface_text = _retire_channel(repo)
    adapter.apply_update(repo, home, expected_preview=adapter.preview_update(repo, home))
    if customized:
        retired.write_bytes(original + b"\n# customized while retired\n")
    (repo / "plugin/harness/codex/surface.py").write_text(surface_text)
    source = repo / "plugin/harness/codex/hooks" / retired.name
    source.write_bytes(original + b"\n# redistributed implementation\n")
    command = ["update", "--repo-root", str(repo), "--codex-home", str(home)]
    if customized:
        before = _files(home)
        with pytest.raises(RuntimeError, match="用户修改"):
            adapter.main(command)
        assert _files(home) == before
        adapter.apply_update(repo, home, expected_preview=adapter.preview_update(repo, home))
    else:
        assert adapter.main(command) == 0
    receipt = adapter._receipt(observer)
    assert retired.name in receipt["files"]
    assert receipt["retired_files"] == [] and receipt["retired_sha256"] == {}
    # The root keeps the entry stub; the shipped entry is in the version folder CURRENT names.
    assert retired.read_bytes() == _stub()
    assert (_running(adapter, home) / retired.name).read_bytes() == source.read_bytes()


def test_library_import_preserves_process_sys_path(adapter):
    before = list(sys.path)
    spec = importlib.util.spec_from_file_location("codex_adapter_mcp_library", ROOT / "scripts/codex_adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert sys.path == before
    assert callable(module.preview_update) and callable(module.apply_update)


def test_install_and_update_persist_source_version_for_e15(adapter, repo, tmp_path, monkeypatch):
    import aiteam

    monkeypatch.setattr(aiteam, "__version__", "999.0.0")
    home = tmp_path / "home/.codex"
    project = repo / "pyproject.toml"
    project.write_text('[project]\nversion = "5.6.7"\n')
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    receipt_path = home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME
    assert json.loads(receipt_path.read_text())["aiteam_version"] == "5.6.7"
    assert json.loads(receipt_path.read_text())["source_branch"] == "master"

    project.write_text('[project]\nversion = "5.6.8"\n')
    preview = adapter.preview_update(repo, home)
    assert preview["baseline"]["version"] == "5.6.8"
    assert any(item["path"] == str(receipt_path) for item in preview["targets"])
    assert json.loads(receipt_path.read_text())["aiteam_version"] == "5.6.7"
    adapter.apply_update(repo, home, expected_preview=preview)
    assert json.loads(receipt_path.read_text())["aiteam_version"] == "5.6.8"
    assert adapter._receipt(receipt_path.parent)["aiteam_version"] == "5.6.8"


@pytest.mark.parametrize("metadata", [None, '[project]\nname = "unknown-version"\n'],
                         ids=["no-pyproject", "no-version"])
def test_receipt_version_stays_unknown_without_source_metadata(adapter, repo, tmp_path, monkeypatch, metadata):
    import aiteam

    monkeypatch.setattr(aiteam, "__version__", "999.0.0")
    project = repo / "pyproject.toml"
    if metadata is None:
        project.unlink()
    else:
        project.write_text(metadata)
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    receipt = adapter._receipt(home / "hooks" / adapter.OBSERVER_DIRNAME)
    assert receipt["aiteam_version"] == ""
    assert adapter.preview_update(repo, home)["baseline"]["version"] == ""


@pytest.mark.parametrize("legacy", [False, True], ids=["mode-recorded", "legacy-mode-inferred"])
def test_update_preserves_hooks_only_receipt_and_custom_registration(adapter, repo, tmp_path, legacy):
    home = tmp_path / "home/.codex"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('[mcp_servers.ai-team-os]\ncommand = "custom-stdio"\nargs = ["--keep"]\n')
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    receipt = home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME
    if legacy:
        body = json.loads(receipt.read_text())
        body.pop("hooks_only")
        receipt.write_text(json.dumps(body))
    hooks = home / "hooks.json"
    document = json.loads(hooks.read_text())
    handler = document["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    handler["command"] = handler["command"].replace("leader-codex", "custom-reader") + " explicit-project-id"
    hooks.write_text(json.dumps(document))
    before_config, before_hooks = config.read_bytes(), hooks.read_bytes()
    _change_source(repo)

    preview = adapter.preview_update(repo, home)
    assert preview["options"]["hooks_only"] is True
    assert not any(item["path"] == str(config) for item in preview["targets"])
    adapter.apply_update(repo, home, expected_preview=preview)

    assert config.read_bytes() == before_config
    assert hooks.read_bytes() == before_hooks
    assert json.loads(receipt.read_text())["hooks_only"] is True
    assert not (home / "bin").exists()


def test_full_update_preserves_python_url_runtime_and_foreign_config(adapter, repo, tmp_path, monkeypatch):
    home = tmp_path / "home/.codex"
    python = python_launcher(tmp_path / "same python")
    runtime = tmp_path / "my runtime"
    adapter.install(repo, home, python, dry_run=False, api_url="http://127.0.0.1:49153", runtime_dir=runtime)
    config = home / "config.toml"
    config.write_text(config.read_text() + 'tool_timeout_sec = 321\nbearer_token_env_var = "PRIVATE_ENV"\n')
    before = config.read_bytes()
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:49154")
    _change_source(repo)

    preview = adapter.preview_update(repo, home)
    assert preview["options"] == {"python": str(python), "api_url": "http://127.0.0.1:49153",
                                  "runtime_dir": str(runtime), "hooks_only": False}
    assert "PRIVATE_ENV" not in json.dumps(preview)
    adapter.apply_update(repo, home, expected_preview=preview)
    assert config.read_bytes() == before


def test_dry_run_json_is_exact_and_writes_nothing(adapter, repo, tmp_path, capsys):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    _change_source(repo)
    capsys.readouterr()
    before, paths = _files(tmp_path), _paths(tmp_path)
    assert adapter.main(["update", "--repo-root", str(repo), "--codex-home", str(home),
                         "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert _files(tmp_path) == before
    assert _paths(tmp_path) == paths
    assert preview == adapter.preview_update(repo, home)
    assert preview["baseline"]["root"] == str(repo)
    assert preview["baseline"]["branch"] == "master"
    assert preview["baseline"]["version"]
    observer = home / "hooks" / adapter.OBSERVER_DIRNAME
    created = {Path(item["path"]) for item in preview["targets"] if item["action"] == "create"}
    # A new release is a new version folder (created whole); the switch rewrites CURRENT and the receipt.
    assert {Path(item["path"]) for item in preview["targets"] if item["action"] == "write"} == {
        observer / "CURRENT", observer / adapter.META_NAME}
    [folder] = {path.parent for path in created}
    assert folder.parent == observer / "versions" and folder != _running(adapter, home)
    assert {path.name for path in created} == {".manifest.json", *adapter._hook_files(adapter._surface(repo))}
    for item in preview["targets"]:
        assert item["summary"]
        assert Path(item["path"]).is_absolute()
        exists = item["action"] == "write"
        assert item["before_sha256"] == (hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() if exists else "")
        if item["source"]:
            assert item["after_sha256"] == hashlib.sha256(Path(item["source"]).read_bytes()).hexdigest()
    assert not list(repo.rglob("__pycache__"))


def test_apply_backs_up_every_changed_file_and_returns_verified_hashes(adapter, repo, tmp_path):
    home = tmp_path / "home/.codex"
    source = repo / "plugin/harness/codex/hooks/channel_unread_codex.py"
    source.chmod(0o750)
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    assert (_running(adapter, home) / source.name).stat().st_mode & 0o777 == 0o750  # the mode of what it copies
    pointer = home / "hooks" / adapter.OBSERVER_DIRNAME / "CURRENT"
    pointer.chmod(0o640)  # a file the update rewrites keeps its permissions
    _change_source(repo)
    preview = adapter.preview_update(repo, home)
    before = {item["path"]: Path(item["path"]).read_bytes() for item in preview["targets"] if item["action"] == "write"}
    result = adapter.apply_update(repo, home, expected_preview=preview)
    assert result["mode"] == "applied"
    assert len(before) >= 2  # CURRENT and the receipt
    for item in result["targets"]:
        if item["path"] in before:
            assert Path(item["backup"]).read_bytes() == before[item["path"]]
            assert ".bak-aiteam-" in item["backup"]
        else:
            assert item["action"] == "create" and item["backup"] == ""
        assert hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() == item["after_sha256"]
    assert pointer.stat().st_mode & 0o777 == 0o640
    assert (_running(adapter, home) / source.name).stat().st_mode & 0o777 == 0o750
    assert adapter.preview_update(repo, home)["nothing_to_do"] is True


def test_modified_hook_needs_explicit_preview_and_keeps_backup(adapter, repo, tmp_path, capsys):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    target = home / "hooks" / adapter.OBSERVER_DIRNAME / "channel_unread_codex.py"
    target.write_bytes(target.read_bytes() + b"\n# deliberate user edit\n")
    customized = target.read_bytes()
    command = ["update", "--repo-root", str(repo), "--codex-home", str(home)]
    before = _files(home)
    with pytest.raises(RuntimeError, match="用户修改"):
        adapter.main(command)
    assert _files(home) == before
    capsys.readouterr()
    assert adapter.main([*command, "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert any(str(target) in warning and "覆盖" in warning for warning in preview["warnings"])
    assert any("普通 update 仍会拒绝" in warning for warning in preview["warnings"])
    preview_path = tmp_path / "approved-preview.json"
    preview_path.write_text(json.dumps(preview))
    assert adapter.main([*command, "--expected-preview", str(preview_path), "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    item = next(item for item in applied["targets"] if item["path"] == str(target))
    assert Path(item["backup"]).read_bytes() == customized
    assert target.read_bytes() == _stub()  # the user's edit of the entry stub was backed up and replaced
    assert (_running(adapter, home) / target.name).read_bytes() == (
        repo / "plugin/harness/codex/hooks" / target.name).read_bytes()


def test_missing_notice_support_is_created_and_unchanged_preview_is_clock_stable(
    adapter, repo, tmp_path, monkeypatch,
):
    from datetime import timedelta

    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    target = _running(adapter, home) / "user_notice.py"  # a support module lives in the version folder only
    target.unlink()
    preview = adapter.preview_update(repo, home)
    current = adapter.utc_now()
    monkeypatch.setattr(adapter, "utc_now", lambda: current + timedelta(minutes=5))
    assert adapter.preview_update(repo, home) == preview
    item = next(item for item in preview["targets"] if item["path"] == str(target))
    assert item["action"] == "create" and item["before_sha256"] == ""
    result = adapter.apply_update(repo, home, expected_preview=preview)
    item = next(item for item in result["targets"] if item["path"] == str(target))
    assert item["backup"] == ""
    assert target.read_bytes() == (repo / "plugin/harness/codex/hooks/user_notice.py").read_bytes()


@pytest.mark.parametrize("drift", ["source", "foreign_registration", "options", "branch"],
                         ids=["source-bytes", "unchanged-file", "effective-options", "baseline"])
def test_apply_refuses_drift_before_any_backup_or_write(adapter, repo, tmp_path, monkeypatch, drift):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    _change_source(repo)
    preview = adapter.preview_update(repo, home)
    options = {}
    if drift == "source":
        _change_source(repo)
    elif drift == "foreign_registration":
        hooks = home / "hooks.json"
        document = json.loads(hooks.read_text())
        document["custom"] = "user changed an unrelated key"
        hooks.write_text(json.dumps(document))
    elif drift == "options":
        options["runtime_dir"] = tmp_path / "different-runtime"
    else:
        original = adapter._baseline
        monkeypatch.setattr(adapter, "_baseline", lambda root: {**original(root), "branch": "different"})
    before, paths = _files(home), _paths(home)
    with pytest.raises(RuntimeError, match="重新预览"):
        adapter.apply_update(repo, home, expected_preview=preview, **options)
    assert _files(home) == before
    assert _paths(home) == paths


def _targets(preview):
    """{path: its bytes before the update, None for a file the update creates}."""
    return {Path(item["path"]): Path(item["path"]).read_bytes() if item["action"] == "write" else None
            for item in preview["targets"]}


def _rolled_back(before):
    """Every target is as it was: rewritten ones restored, created ones gone, and so the new version folder."""
    assert {path: path.read_bytes() if path.exists() else None for path in before} == before
    assert not any(path.parent.exists() for path, data in before.items() if data is None and "versions" in path.parts)


@pytest.mark.parametrize("failing", ["hook_core.py", ".aiteam-codex-install.json"],
                         ids=["while-writing-the-version-folder", "after-the-switch"])
def test_failed_update_rolls_back_all_written_targets(adapter, repo, tmp_path, monkeypatch, failing):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    _change_source(repo)
    _change_source(repo, "hook_core.py")
    preview = adapter.preview_update(repo, home)
    before = _targets(preview)
    original = adapter._write_bytes

    def fail_on(root, path, content, mode=None):
        if path.name == failing:
            raise OSError("injected mid-transaction failure")
        original(root, path, content, mode)

    monkeypatch.setattr(adapter, "_write_bytes", fail_on)
    with pytest.raises(OSError, match="injected"):
        adapter.apply_update(repo, home, expected_preview=preview)
    _rolled_back(before)


def _failing_update(adapter, repo, home, monkeypatch, failing):
    """Install, change two sources, and make the write of the observer file ``failing`` fail.

    Returns (preview, the paths written in order, whether the failure has happened).
    """
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    _change_source(repo)
    _change_source(repo, "hook_core.py")
    preview = adapter.preview_update(repo, home)
    original, written, failed = adapter._managed.write_bytes, [], []

    def write(root, path, content, *, mode=None):  # every write, the version store's switch of CURRENT too
        if path.name == failing and path.parent.name == adapter.OBSERVER_DIRNAME and not failed:
            failed.append(path)
            raise OSError("injected mid-transaction failure")
        original(root, path, content, mode=mode)
        written.append(path)

    monkeypatch.setattr(adapter._managed, "write_bytes", write)
    return preview, written, failed


def test_rollback_rewrites_only_what_the_failed_update_changed(adapter, repo, tmp_path, monkeypatch):
    """Review round 7: an item the update never reached keeps its inode (it is not rewritten)."""
    home = tmp_path / "home/.codex"
    preview, written, _failed = _failing_update(adapter, repo, home, monkeypatch, "CURRENT")
    before = _targets(preview)
    inodes = {path: path.stat().st_ino for path, data in before.items() if data is not None}
    with pytest.raises(OSError, match="injected"):
        adapter.apply_update(repo, home, expected_preview=preview)
    # Design §3.5: the whole version folder is written before CURRENT; nothing after it was reached.
    assert written and all("versions" in path.parts for path in written)
    assert {path for path in before if "versions" in path.parts} == set(written)
    untouched = [path for path in inodes if "versions" not in path.parts and path.name != "CURRENT"]
    assert untouched, "the test needs existing items after the failure"
    assert {path: path.stat().st_ino for path in untouched} == {path: inodes[path] for path in untouched}
    _rolled_back(before)


def test_one_failed_restore_does_not_stop_the_rest(adapter, repo, tmp_path, monkeypatch):
    """Review round 7: a single I/O error while rolling back is noted and the other items are still restored."""
    home = tmp_path / "home/.codex"
    preview, _written, failed = _failing_update(adapter, repo, home, monkeypatch, adapter.META_NAME)
    before = _targets(preview)
    stuck = home / "hooks" / adapter.OBSERVER_DIRNAME / "CURRENT"  # switched before the receipt fails
    assert before[stuck] is not None
    managed_write = adapter._managed.write_bytes

    def restore_write(root, path, content, **options):
        if path == stuck and failed:  # rolling back now
            raise OSError("disk gone while restoring")
        managed_write(root, path, content, **options)

    monkeypatch.setattr(adapter._managed, "write_bytes", restore_write)
    with pytest.raises(OSError, match="injected") as caught:
        adapter.apply_update(repo, home, expected_preview=preview)
    assert any(str(stuck) in note for note in getattr(caught.value, "__notes__", []))
    others = {path: data for path, data in before.items() if path != stuck}
    assert {path: path.read_bytes() if path.exists() else None for path in others} == others


def test_upgrade_rejects_dirty_repo_without_running_mutations(adapter, repo, tmp_path, monkeypatch):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    (repo / "dirty.txt").write_text("unsaved work")
    original = adapter.subprocess.run
    commands = []

    def record(command, **kwargs):
        commands.append(command)
        return original(command, **kwargs)

    monkeypatch.setattr(adapter.subprocess, "run", record)
    with pytest.raises(RuntimeError, match="工作区不干净"):
        adapter.upgrade(repo, home, hooks_only=True)
    assert all(_is_git_read(command) for command in commands)
    assert commands[-1][3:] == ["status", "--porcelain", "--untracked-files=all"]


@pytest.mark.parametrize("hooks_only", [True, False], ids=["hooks-only", "full-mcp"])
def test_upgrade_orders_stub_commands_and_preserves_receipt(adapter, repo, tmp_path, monkeypatch, hooks_only):
    home = tmp_path / "home/.codex"
    python = python_launcher(tmp_path / "selected-python")
    runtime = tmp_path / "runtime"
    adapter.install(repo, home, python, dry_run=False, hooks_only=hooks_only,
                    api_url="http://127.0.0.1:49153", runtime_dir=runtime)
    original = adapter.subprocess.run
    commands = []

    def controlled(command, **kwargs):
        commands.append(command)
        if _is_git_read(command):
            return original(command, **kwargs)
        # Never run pip, pull, status's network probe or the installed adapter.
        assert kwargs["cwd"] == repo and kwargs["check"] is True
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(adapter.subprocess, "run", controlled)
    assert adapter.upgrade(repo, home) == 0
    writes = [command for command in commands if not _is_git_read(command)]
    assert writes[0] == ["git", "-C", str(repo), "pull", "--ff-only"]
    assert writes[1] == [str(python), str(repo / "install.py"), "--package"]
    assert [command[2] for command in writes[2:]] == ["update", "status"]
    for command in writes[2:]:
        assert command[:2] == [str(python), str(repo / "scripts/codex_adapter.py")]
        assert command[command.index("--python") + 1] == str(python)
        assert ("--hooks-only" in command) is hooks_only
        if not hooks_only:
            assert command[command.index("--api-url") + 1] == "http://127.0.0.1:49153"
            assert command[command.index("--runtime-dir") + 1] == str(runtime)


@pytest.mark.parametrize("selection", ["ordinary", "orca", "explicit"])
def test_upgrade_refreshes_the_same_homes_as_update(adapter, repo, tmp_path, monkeypatch, selection):
    # Given a default installation, a recorded custom home and an unrecorded live home.
    if selection == "orca" and os.name == "nt":
        pytest.skip("Orca managed hook symlinks on the local POSIX host")
    default = tmp_path / "home/.codex"
    recorded, live = tmp_path / "recorded", tmp_path / "live"
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ORCA_USER_DATA_PATH", raising=False)
    monkeypatch.setattr(adapter, "_live_homes", lambda: [live])
    monkeypatch.setattr(adapter, "_using_login_home", lambda: True)
    args = ["--repo-root", str(repo)]
    for home in (default, recorded):
        assert adapter.main(["install", *args, "--codex-home", str(home), "--hooks-only"]) == 0
    assert adapter.install(repo, live, Path(sys.executable), dry_run=False, hooks_only=True) == 0
    homes = (default, recorded, live)
    before = {home: _running(adapter, home) for home in homes}

    account_files = {}
    if selection == "orca":
        account = default.parent / "Library/Application Support/orca/codex-accounts/account-1/home"
        account.mkdir(parents=True)
        (account / ".orca-managed-home").write_text("account-1\n")
        for name in ("hooks", "agents"):
            (account / name).symlink_to(default / name, target_is_directory=True)
        for name, data in (("hooks.json", (default / "hooks.json").read_bytes()), ("config.toml", b'model = "orca"\n')):
            path = account / name
            path.write_bytes(data)
            account_files[path] = data
        monkeypatch.setenv("CODEX_HOME", str(account))
    if selection == "explicit":
        args += ["--codex-home", str(recorded)]
    monkeypatch.chdir(tmp_path)
    if selection == "ordinary":
        monkeypatch.setenv("CODEX_HOME", str(default.relative_to(tmp_path)))
    _change_source(repo)
    real_run = subprocess.run
    child_commands = []

    def run(command, **kwargs):
        if (command[0] == "git" and command[3] == "pull") or command[-1] == "--package":
            return subprocess.CompletedProcess(command, 0)
        if command[1] == str(repo / adapter.ADAPTER_SCRIPT):
            child_commands.append(command[2:])
            if command[2] == "update":
                assert kwargs["cwd"] == (repo if selection == "explicit" else tmp_path)
            rc = adapter.main(command[2:])
            if kwargs.get("check") and rc:
                raise subprocess.CalledProcessError(rc, command)
            return subprocess.CompletedProcess(command, rc)
        return real_run(command, **kwargs)

    # When the operator upgrades after an offline source change and package step.
    monkeypatch.setattr(adapter.subprocess, "run", run)
    if selection == "orca":
        with pytest.raises(ValueError, match="由 Orca 管理"):
            adapter.main(["upgrade", *args, "--codex-home", str(account)])
    assert adapter.main(["upgrade", *args]) == 0

    # Then the installed CURRENT pointers change only in the selected update scope.
    assert [command[0] for command in child_commands] == ["update", "status"]
    expected = {recorded} if selection == "explicit" else set(homes)
    assert {home for home in homes if _running(adapter, home) != before[home]} == expected
    assert all(path.read_bytes() == data for path, data in account_files.items())


@pytest.mark.parametrize("fail_step", ["pull", "pip", "update"], ids=["pull-failed", "pip-failed", "update-failed"])
def test_upgrade_stops_on_first_failure(adapter, repo, tmp_path, monkeypatch, fail_step):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    original = adapter.subprocess.run
    steps = []

    def controlled(command, **kwargs):
        if _is_git_read(command):
            return original(command, **kwargs)
        step = "pull" if "pull" in command else "pip" if "--package" in command else command[2]
        steps.append(step)
        if step == fail_step:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(adapter.subprocess, "run", controlled)
    with pytest.raises(subprocess.CalledProcessError):
        adapter.upgrade(repo, home, hooks_only=True)
    assert steps == ["pull", "pip", "update"][:["pull", "pip", "update"].index(fail_step) + 1]


def test_upgrade_dry_run_only_checks_worktree(adapter, repo, tmp_path, monkeypatch):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    original = adapter.subprocess.run
    commands = []

    def readonly(command, **kwargs):
        commands.append(command)
        assert _is_git_read(command)
        return original(command, **kwargs)

    monkeypatch.setattr(adapter.subprocess, "run", readonly)
    before = _files(tmp_path)
    assert adapter.upgrade(repo, home, hooks_only=True, dry_run=True) == 0
    assert len(commands) == 3  # source, clean state, source again before the pip step
    assert _files(tmp_path) == before


@pytest.mark.parametrize(("case", "message"), [
    ("other-worktree", "不是回执中的安装树"),
    ("other-repo", "不是回执中的安装树"),
    ("detached", "detached HEAD"),
    ("unrecorded-branch", "未获安装回执认可"),
    ("legacy-branch", "未获安装回执认可"),
    ("nested-receipt", "Git 顶层目录不一致"),
    ("missing-receipt", "缺少有效的 repo_root"),
], ids=["other-worktree", "other-repo", "detached", "unrecorded-branch", "legacy-branch",
        "nested-receipt", "missing-receipt"])
def test_upgrade_rejects_unapproved_git_source_before_mutations(
    adapter, repo, tmp_path, monkeypatch, case, message,
):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    receipt_path = home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME
    receipt = json.loads(receipt_path.read_text())
    requested = repo
    if case == "other-worktree":
        requested = tmp_path / "alternate-worktree"
        _git(repo, "worktree", "add", "--detach", str(requested), "HEAD")
    elif case == "other-repo":
        requested = tmp_path / "other-repo"
        _git(repo, "init", "--initial-branch=master", str(requested))
    elif case == "detached":
        _git(repo, "checkout", "--detach", "HEAD")
    elif case in {"unrecorded-branch", "legacy-branch"}:
        _git(repo, "checkout", "-b", "unapproved-feature")
        if case == "legacy-branch":
            receipt.pop("source_branch")
            receipt_path.write_text(json.dumps(receipt))
    elif case == "nested-receipt":
        requested = repo / "nested-source"
        requested.mkdir()
        receipt["repo_root"] = str(requested)
        receipt_path.write_text(json.dumps(receipt))
    elif case == "missing-receipt":
        receipt_path.unlink()
    original = adapter.subprocess.run
    mutations = []

    def controlled(command, **kwargs):
        if _is_git_read(command):
            return original(command, **kwargs)
        # Keep even the inverse/mutant run from doing a real pull or pip install.
        mutations.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(adapter.subprocess, "run", controlled)
    before = _files(home)
    with pytest.raises(RuntimeError, match=message) as error:
        adapter.upgrade(requested, home, hooks_only=True)
    assert mutations == []
    assert _files(home) == before
    text = str(error.value)
    assert "--codex-home" in text and str(home) in text
    if case != "missing-receipt":
        assert "--repo-root" in text and str(receipt["repo_root"]) in text


@pytest.mark.parametrize("case", ["recorded-branch", "master", "legacy-master"],
                         ids=["recorded-branch", "master-with-recorded-branch", "legacy-master"])
def test_upgrade_allows_only_recorded_branch_or_master(adapter, repo, tmp_path, monkeypatch, case):
    home = tmp_path / "home/.codex"
    _git(repo, "checkout", "-b", "installed-release")
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    receipt_path = home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME
    receipt = json.loads(receipt_path.read_text())
    assert receipt["source_branch"] == "installed-release"
    if case != "recorded-branch":
        _git(repo, "checkout", "master")
    if case == "legacy-master":
        receipt.pop("source_branch")
        receipt_path.write_text(json.dumps(receipt))
    original = adapter.subprocess.run
    mutations = []

    def controlled(command, **kwargs):
        if _is_git_read(command):
            return original(command, **kwargs)
        mutations.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(adapter.subprocess, "run", controlled)
    assert adapter.upgrade(repo, home) == 0
    assert len(mutations) == 4
    assert mutations[1][1:] == [str(repo / "install.py"), "--package"]


def test_upgrade_rechecks_branch_after_pull_before_pip(adapter, repo, tmp_path, monkeypatch):
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    original = adapter.subprocess.run
    mutations = []

    def controlled(command, **kwargs):
        if _is_git_read(command):
            return original(command, **kwargs)
        mutations.append(command)
        if command[0] == "git" and "pull" in command:
            original(["git", "-C", str(repo), "checkout", "--detach", "HEAD"],
                     check=True, capture_output=True)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(adapter.subprocess, "run", controlled)
    with pytest.raises(RuntimeError, match="detached HEAD"):
        adapter.upgrade(repo, home)
    assert len(mutations) == 1 and "pull" in mutations[0]


def _linked_home(adapter, repo, tmp_path):
    """A Codex home that is a link (allowed), installed, with a source change pending."""
    real = tmp_path / "codex-real"
    real.mkdir()
    home = tmp_path / "home/.codex"
    home.parent.mkdir(parents=True, exist_ok=True)
    home.symlink_to(real, target_is_directory=True)
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    _change_source(repo)
    _change_source(repo, "hook_core.py")
    return real, home


def _snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_home_pointed_at_an_identical_copy_after_the_preview_voids_it(adapter, repo, tmp_path):
    """Review round 9: the preview binds the physical home (realpath, device, inode), not only bytes."""
    real, home = _linked_home(adapter, repo, tmp_path)
    preview = adapter.preview_update(repo, home)
    assert preview["targets"]
    copy = tmp_path / "codex-copy"
    shutil.copytree(real, copy, symlinks=True)
    home.unlink()
    home.symlink_to(copy, target_is_directory=True)
    before = _snapshot(copy)
    with pytest.raises(RuntimeError, match="预览"):
        adapter.apply_update(repo, home, expected_preview=preview)
    assert _snapshot(copy) == before


def test_a_batch_stays_on_the_physical_home_it_started_with(adapter, repo, tmp_path, monkeypatch):
    real, home = _linked_home(adapter, repo, tmp_path)
    preview = adapter.preview_update(repo, home)
    copy = tmp_path / "codex-copy"
    shutil.copytree(real, copy, symlinks=True)
    before_copy = _snapshot(copy)
    original, repointed = adapter._write_bytes, []

    def write(root, path, content, mode=None):
        original(root, path, content, mode)
        if not repointed:  # someone points the home elsewhere in the middle of the batch
            repointed.append(path)
            home.unlink()
            home.symlink_to(copy, target_is_directory=True)

    monkeypatch.setattr(adapter, "_write_bytes", write)
    adapter.apply_update(repo, home, expected_preview=preview)
    assert _snapshot(copy) == before_copy, "nothing of the batch landed in the other folder"
    for item in preview["targets"]:
        relative = Path(item["path"]).relative_to(home)
        assert hashlib.sha256((real / relative).read_bytes()).hexdigest() == item["after_sha256"]


def test_a_linked_home_update_is_reported_as_the_success_it_is(adapter, repo, tmp_path):
    """Review round 10: the backups of a batch pinned to the physical home are reported where the API
    looks for them (next to each approved path), so a successful update validates."""
    from aiteam.services import codex_config_change

    _real, home = _linked_home(adapter, repo, tmp_path)
    preview = adapter.preview_update(repo, home)
    result = adapter.apply_update(repo, home, expected_preview=preview)
    assert any(item["backup"] for item in result["targets"])
    codex_config_change._validate(result, repo, home, Path(result["options"]["python"]), applied=True)


def test_one_unreadable_role_file_does_not_block_the_update(adapter, repo, tmp_path, capsys):
    """Review round 10: it is skipped and named; the receipt keeps tracking it; everything else is updated."""
    home = tmp_path / "home/.codex"
    adapter.install(repo, home, Path(sys.executable), dry_run=False, hooks_only=True)
    role = home / "agents" / "reviewer.toml"
    recorded = json.loads((home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME).read_text())["agents"]
    _change_source(repo)
    role.chmod(0)
    try:
        preview = adapter.preview_update(repo, home)
        result = adapter.apply_update(repo, home, expected_preview=preview)
    finally:
        role.chmod(0o644)
    assert any("reviewer.toml" in warning and "无法判定" in warning for warning in result["warnings"])
    assert any(item["path"].endswith("channel_unread_codex.py") for item in result["targets"])
    receipt = json.loads((home / "hooks" / adapter.OBSERVER_DIRNAME / adapter.META_NAME).read_text())
    assert receipt["agents"]["reviewer.toml"] == recorded["reviewer.toml"], "still tracked"
