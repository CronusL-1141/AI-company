"""E11 installed_copy_stale and E15 host_version_mismatch detectors (batch B).

The hook chain is installed the way the source installer does it (hook_versions.plan
and apply: a version folder, CURRENT, an entry stub under every entry name) and judged
as one item against the baseline's version name (docs/atomic-install-design.md §3.10);
skills and commands are judged by the asset ledger of the baseline tree.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from aiteam.clock import utc_now
from aiteam.hooks import hook_versions
from aiteam.services.notices import ledger
from aiteam.services.notices.detectors import DetectContext, NoDataError
from aiteam.services.notices.detectors import installed_copies as copies
from aiteam.services.notices.detectors.host_versions import HostVersionsDetector
from aiteam.services.notices.detectors.installed_copies import InstalledCopiesDetector
from aiteam.types import NoticeStatus

from .conftest import request, write_json

INSTALLER = '''
HOOK_SURFACE: list = [
    ("SessionStart", "", [("session_bootstrap.py", "", 15)]),
    ("PreToolUse", "Bash", [("workflow_reminder.py", "", 5), ("send_event.py", "PreToolUse", 5)]),
]
HOOK_SCRIPTS = tuple(s for _e, _m, entries in HOOK_SURFACE for s, _a, _t in entries)
HOOK_SUPPORT_MODULES: tuple[str, ...] = ("user_notice.py",)
'''
# What that installer distributes: the registered entries, then the modules they load.
ENTRIES = ("session_bootstrap.py", "workflow_reminder.py", "send_event.py")
SUPPORT = ("user_notice.py",)
CHAIN = "hooks/ai-team-os"
# Every version of the skill and the command the tree ever shipped (v1 older, v2 current).
ASSETS = {"skills/os-release/SKILL.md": ("release v1\n", "release v2\n"),
          "commands/os-doctor.md": ("doctor v1\n", "doctor v2\n")}


def make_source_tree(root: Path) -> Path:
    hooks = root / "plugin" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("session_bootstrap.py", "workflow_reminder.py", "send_event.py", "user_notice.py",
                 "auto_install.py", "uninstall_main_chain.py", "hook_core.py"):
        (hooks / name).write_text(f"# {name} v2\n", encoding="utf-8")
    for relative, versions in ASSETS.items():
        (root / "plugin" / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / "plugin" / relative).write_text(versions[-1], encoding="utf-8")
    write_json(root / "plugin" / "config" / "asset-ledger.json", {"active": {
        relative: sorted(hashlib.sha256(text.encode()).hexdigest() for text in versions)
        for relative, versions in ASSETS.items()}, "retired": {}})
    (root / "plugin" / "agents").mkdir(parents=True)
    (root / "plugin" / "agents" / "team-member.md").write_text("member v2\n", encoding="utf-8")
    (root / "install.py").write_text(INSTALLER, encoding="utf-8")
    (root / "src" / "aiteam").mkdir(parents=True)
    (root / "src" / "aiteam" / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    return root


def release_of(root: Path) -> hook_versions.Release:
    """The hook chain the source installer of ``root`` installs (its entries and support modules)."""
    return hook_versions.Release.from_folder(root / "plugin" / "hooks", ENTRIES + SUPPORT, ENTRIES, "9.9.9")


def install_chain(config: Path, root: Path) -> str:
    """Install ``root``'s hook chain into ``config`` as the source installer does; the version name."""
    planned = hook_versions.plan(config, config / CHAIN, release_of(root), installed_by="source")
    hook_versions.apply(planned, owner={"installed_by": "source", "baseline": str(root), "version": "9.9.9"})
    return planned.name


def rebuild(root: Path, name: str = "workflow_reminder.py") -> None:
    """The checkout moved on: one hook file has new bytes, so the installed chain is behind."""
    (root / "plugin" / "hooks" / name).write_text(f"# {name} v3\n", encoding="utf-8")


def install_copies(home: Path, root: Path) -> Path:
    """What a source install leaves behind, all current."""
    config = home / ".claude"
    config.mkdir(parents=True, exist_ok=True)
    install_chain(config, root)
    (config / CHAIN / "mail_reminder.py").write_text("# the user's own hook\n", encoding="utf-8")
    for relative in ("skills/os-release/SKILL.md", "commands/os-doctor.md", "agents/team-member.md"):
        target = config / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((root / "plugin" / relative).read_bytes())
    (config / "skills" / "mine").mkdir(parents=True)
    (config / "skills" / "mine" / "SKILL.md").write_text("user skill\n", encoding="utf-8")
    data = home / ".aiteam"
    data.mkdir(parents=True, exist_ok=True)
    (data / "install_path.txt").write_text(str(root), encoding="utf-8")
    return config


@pytest.fixture()
def source_install(isolated_home, tmp_path, monkeypatch):
    root = make_source_tree(tmp_path / "checkout")
    monkeypatch.setattr(copies, "_api_source_root", lambda: root)
    copies._cache.clear()
    config = install_copies(isolated_home, root)
    return root, config


def _ctx(repo):
    return DetectContext(host="cc", event="SessionStart", source="startup", session_id="s1", cwd="",
                         project_id="", facts={}, now=utc_now(), repo=repo)


def _touch_newer(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000))


async def test_current_install_reports_nothing(repo, source_install):
    assert await InstalledCopiesDetector().detect(_ctx(repo)) == []


async def test_changed_and_missing_copies_are_stale(repo, source_install):
    root, config = source_install
    installed = release_of(root).name
    (config / CHAIN / "versions" / installed / "user_notice.py").unlink()  # the chain is not whole
    (config / "skills" / "os-release" / "SKILL.md").write_text("release v1\n", encoding="utf-8")
    diff = copies.compare_sync()
    assert [(item.relative, item.missing) for item in diff.stale] == [("skills/os-release/SKILL.md", False)]
    assert (diff.chain.relative, diff.chain.current, diff.chain.expected) == (CHAIN, installed, installed)
    [problem] = diff.chain.problems
    assert (problem.path, problem.state) == (config / CHAIN / "versions" / installed / "user_notice.py", "missing")
    assert diff.baseline.branch == "master" and diff.baseline.version == "9.9.9"
    [hit] = await InstalledCopiesDetector().detect(_ctx(repo))
    assert hit.key == diff.key and hit.variant == "chain_behind"
    assert hit.params == {"n": 2, "cur": installed, "base": installed}
    # The checkout moves on: the chain runs an older version than the baseline gives.
    rebuild(root)
    diff = copies.compare_sync()
    assert (diff.chain.current, diff.chain.expected) == (installed, release_of(root).name) and diff.behind == 2


async def test_a_flat_chain_from_before_versions_is_behind(repo, source_install, isolated_home):
    """A chain an older installer laid out flat runs no version at all: one item, current "flat"."""
    root, config = source_install
    chain = config / CHAIN
    for path in sorted(chain.rglob("*"), reverse=True):  # what that installer left: plain copies, no record
        path.unlink() if path.is_file() else path.rmdir()
    for name in ENTRIES + SUPPORT:
        (chain / name).write_bytes((root / "plugin" / "hooks" / name).read_bytes())
    diff = copies.compare_sync()
    assert diff.stale == () and (diff.chain.current, diff.chain.expected) == ("flat", release_of(root).name)


async def test_not_distributed_hooks_and_user_files_never_count(repo, source_install):
    root, config = source_install
    # hook_core.py and the plugin-only scripts are not installed by the source installer.
    version = config / CHAIN / "versions" / release_of(root).name
    assert not (config / CHAIN / "hook_core.py").exists() and not (version / "hook_core.py").exists()
    (config / "skills" / "mine" / "SKILL.md").write_text("changed\n", encoding="utf-8")
    (config / "commands" / "os-doctor.md").unlink()  # a removed command is the user's choice
    diff = copies.compare_sync()
    assert diff.stale == () and diff.chain is None


async def test_in_place_edit_invalidates_the_cache(repo, source_install):
    root, config = source_install
    target = config / CHAIN / "versions" / release_of(root).name / "send_event.py"
    assert copies.compare_sync().chain is None
    original = target.read_bytes()
    target.write_bytes(original.replace(b"v2", b"v3"))  # same size, same folder mtime
    _touch_newer(target)
    [problem] = copies.compare_sync().chain.problems
    assert (problem.path, problem.state) == (target, "modified")


async def test_unparseable_installer_skips_the_chain_but_still_compares(repo, source_install):
    """Without the installer's lists the baseline's version name is unknown: the chain is not judged, the rest is."""
    root, config = source_install
    (root / "install.py").write_text("HOOK_SURFACE = build()\n", encoding="utf-8")
    rebuild(root)
    (config / "commands" / "os-doctor.md").write_text("doctor v1\n", encoding="utf-8")
    diff = copies.compare_sync()
    assert diff.chain is None
    assert [item.relative for item in diff.stale] == ["commands/os-doctor.md"]


async def test_worktree_branch_is_read_from_the_gitdir_pointer(tmp_path):
    gitdir = tmp_path / "main" / ".git" / "worktrees" / "b"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/cc/notice-b\n", encoding="utf-8")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    assert copies.git_branch(tree) == "cc/notice-b"
    (gitdir / "HEAD").write_text("0123456789abcdef\n", encoding="utf-8")
    assert copies.git_branch(tree) == "detached 01234567"


async def test_no_source_install_no_finding(repo, isolated_home, monkeypatch):
    monkeypatch.setattr(copies, "_api_source_root", lambda: None)
    assert await InstalledCopiesDetector().detect(_ctx(repo)) == []


async def test_source_install_without_baseline_is_no_data(repo, isolated_home, tmp_path, monkeypatch):
    monkeypatch.setattr(copies, "_api_source_root", lambda: None)
    write_json(isolated_home / ".aiteam" / "install-state.json", {})
    (isolated_home / ".aiteam" / "install_path.txt").write_text(
        str(tmp_path / "gone"), encoding="utf-8")
    with pytest.raises(NoDataError):
        await InstalledCopiesDetector().detect(_ctx(repo))


def _plugin(home: Path, version: str = "1.14.0") -> None:
    write_json(home / ".claude" / "plugins" / "installed_plugins.json", {
        "plugins": {"ai-team-os@market": [{"installPath": str(home / "p"), "version": version}]},
    })


async def test_plugin_sync_failure_variant(repo, isolated_home, monkeypatch):
    monkeypatch.setattr(copies, "_api_source_root", lambda: None)
    _plugin(isolated_home)
    state = isolated_home / ".aiteam" / "install-state.json"
    write_json(state, {"phase": "installed"})
    assert await InstalledCopiesDetector().detect(_ctx(repo)) == []
    write_json(state, {"phase": "installed", "sync_failed": {"n": 2, "files": ["a.py", "b.py"]}})
    [hit] = await InstalledCopiesDetector().detect(_ctx(repo))
    assert hit.variant == "plugin_sync_failed" and hit.params == {"n": 2}
    assert hit.key.startswith("installed_copy_stale:cc:plugin:")


async def test_source_install_owns_copies_even_with_the_plugin_enabled(repo, source_install, isolated_home):
    root, _config = source_install
    _plugin(isolated_home)
    installed = release_of(root).name
    rebuild(root)
    [hit] = await InstalledCopiesDetector().detect(_ctx(repo))
    assert hit.variant == "chain_behind" and hit.params == {"n": 1, "cur": installed, "base": release_of(root).name}


async def test_stale_copies_reach_the_session_start_line_and_clear(repo, source_install):
    root, config = source_install
    installed = release_of(root).name
    rebuild(root)
    shown = await ledger.pending(repo, request())
    assert f"Hook chain is behind: running {installed}, baseline {release_of(root).name}" in shown.user_text
    assert "sync OS install" in shown.user_text
    assert 'os_config_change("sync_installed_copies")' in shown.model_text
    [row] = (await repo.list_notices(key_prefix="installed_copy_stale:"))[0]
    assert row.status == NoticeStatus.ACTIVE
    install_chain(config, root)  # the update: CURRENT now names the baseline's version
    await ledger.pending(repo, request(session="s2"))
    [row] = (await repo.list_notices(key_prefix="installed_copy_stale:"))[0]
    assert row.status == NoticeStatus.CLEARED


def _receipt(home: Path, **fields) -> None:
    write_json(home / ".codex" / "hooks" / "ai-team-os-observer" / ".aiteam-codex-install.json",
               {"schema": 1, **fields})


async def test_host_versions_needs_both_sides(repo, isolated_home, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    detector = HostVersionsDetector()
    with pytest.raises(NoDataError):
        await detector.detect(_ctx(repo))
    _plugin(isolated_home, "1.14.0")
    _receipt(isolated_home, repo_root="/x")  # today's receipt: no version field
    with pytest.raises(NoDataError):
        await detector.detect(_ctx(repo))
    _receipt(isolated_home, aiteam_version="1.14.0")
    assert await detector.detect(_ctx(repo)) == []
    _receipt(isolated_home, aiteam_version="1.13.1")
    [hit] = await detector.detect(_ctx(repo))
    assert hit.key == "host_version_mismatch:1.14.0:1.13.1"
    # Codex is older: the hit is Codex's, in its own words and with its own update steps.
    assert hit.host == "codex" and hit.variant == "codex"
    assert hit.params == {"mine": "v1.13.1", "other": "v1.14.0"}


async def test_host_versions_ignores_a_source_install(repo, isolated_home, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (isolated_home / ".aiteam").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".aiteam" / "install_path.txt").write_text("/src", encoding="utf-8")
    _receipt(isolated_home, aiteam_version="1.13.1")
    with pytest.raises(NoDataError):
        await HostVersionsDetector().detect(_ctx(repo))


# Who owns the copies is the main chain's owner record of this config folder
# (docs/config-dir-compat-design.md §4.3), not the machine-wide install_path.txt.

def _own(config: Path, installed_by: str | None) -> None:
    if installed_by is None:
        (config / CHAIN / ".chain-owner.json").unlink(missing_ok=True)
    else:
        hook_versions.write_owner(config, config / CHAIN, {"installed_by": installed_by, "baseline": "/x",
                                                           "version": "1"})


async def test_a_source_owner_record_owns_the_copies_without_install_path(repo, source_install, isolated_home):
    root, config = source_install
    (isolated_home / ".aiteam" / "install_path.txt").unlink()
    _own(config, "source")
    rebuild(root)
    [hit] = await InstalledCopiesDetector().detect(_ctx(repo))
    assert hit.variant == "chain_behind" and hit.params["n"] == 1


async def test_a_plugin_owner_record_is_not_compared_against_a_source_tree(repo, source_install, isolated_home):
    """install_path.txt says a source install exists on this machine; this folder's chain is the plugin's."""
    root, config = source_install
    _plugin(isolated_home)
    _own(config, "plugin")
    rebuild(root)
    assert await InstalledCopiesDetector().detect(_ctx(repo)) == []


@pytest.mark.parametrize(("install_path", "stale"), [(True, 1), (False, 0)])
async def test_without_an_owner_record_the_older_rule_decides(repo, source_install, isolated_home,
                                                              install_path, stale):
    root, config = source_install
    _own(config, None)
    if not install_path:
        (isolated_home / ".aiteam" / "install_path.txt").unlink()
    rebuild(root)
    assert len(await InstalledCopiesDetector().detect(_ctx(repo))) == stale


async def test_an_agent_template_the_user_owns_is_not_stale(repo, source_install):
    """With a template ledger in the baseline, only OS-shipped older bytes count as a stale agent copy."""
    root, config = source_install
    ledger_path = root / "plugin" / "config" / "agent-template-ledger.json"
    versions = sorted(hashlib.sha256(text).hexdigest() for text in (b"member v1\n", b"member v2\n"))
    ledger_path.write_text(json.dumps({"active": {"team-member.md": versions}, "retired": {}}), encoding="utf-8")
    copy = config / "agents" / "team-member.md"
    copy.write_text("member v1\n", encoding="utf-8")
    assert [item.relative for item in copies.compare_sync().stale] == ["agents/team-member.md"]
    copy.write_text("member v2, plus my own rule\n", encoding="utf-8")
    _touch_newer(copy)
    assert copies.compare_sync().stale == ()


async def test_without_a_ledger_no_agent_template_is_offered_for_replacement(repo, source_install):
    """Ownership cannot be proven without the ledger: an agent copy that differs is left out."""
    _root, config = source_install
    (config / "agents" / "team-member.md").write_text("my own team member\n", encoding="utf-8")
    assert copies.compare_sync().stale == ()


async def test_a_changed_ledger_invalidates_the_cache(repo, source_install):
    root, config = source_install
    ledger_path = root / "plugin" / "config" / "agent-template-ledger.json"
    v2 = hashlib.sha256(b"member v2\n").hexdigest()
    ledger_path.write_text(json.dumps({"active": {"team-member.md": [v2]}, "retired": {}}), encoding="utf-8")
    (config / "agents" / "team-member.md").write_text("member v1\n", encoding="utf-8")
    assert copies.compare_sync().stale == (), "v1 is not a version the ledger knows: the user's"
    v1 = hashlib.sha256(b"member v1\n").hexdigest()
    ledger_path.write_text(json.dumps({"active": {"team-member.md": sorted([v1, v2])}, "retired": {}}),
                           encoding="utf-8")
    assert [item.relative for item in copies.compare_sync().stale] == ["agents/team-member.md"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="permission bits are not enforced")
async def test_an_unreadable_copy_is_not_offered_for_replacement(repo, source_install):
    """A copy that cannot be read is "cannot be determined": left out of the plan, never replaced (design §10.4 B)."""
    _root, config = source_install
    copy = config / "commands" / "os-doctor.md"
    copy.write_text("doctor v1\n", encoding="utf-8")  # an older shipped version, were it readable
    copy.chmod(0)
    try:
        assert copies.compare_sync().stale == ()
    finally:
        copy.chmod(0o644)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="permission bits are not enforced")
async def test_a_folder_that_cannot_be_searched_never_stops_the_comparison(repo, source_install):
    """Looking for a link under a folder without search permission is a read error, not an exception."""
    _root, config = source_install
    (config / "commands" / "os-doctor.md").write_text("doctor v1\n", encoding="utf-8")
    folder = config / "hooks" / "ai-team-os"
    folder.chmod(0o600)
    try:
        diff = copies.compare_sync()
    finally:
        folder.chmod(0o755)
    assert [item.relative for item in diff.stale] == ["commands/os-doctor.md"]
