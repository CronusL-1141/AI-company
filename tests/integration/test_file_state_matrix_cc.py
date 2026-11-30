"""B matrix of design §10.4, Claude Code side: the five template entries x every file situation.

One target, ``agents/team-member.md`` (shipped now and in v1.17.1, so it has an older
OS version). Each cell runs the real entry with HOME and CLAUDE_CONFIG_DIR in tmp and
checks the action table: no exception, the expected outcome, the user's bytes
unchanged, and the path named in the output.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAME = "team-member.md"
SHIPPED = (ROOT / "plugin" / "agents" / NAME).read_bytes()
OLD = (ROOT / "tests" / "fixtures" / "agent-templates-v1.17.1" / NAME).read_bytes()
MINE = b"---\nname: team-member\n---\nthe user's own\n"
SITUATIONS = ("current", "stale", "users", "missing", "file-link", "folder-link-empty", "folder-link-dangling",
              "same-name-folder", "unknown")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def cell(tmp_path, monkeypatch, request):
    """(config, agents, target, the user's thing to compare afterwards, its bytes) for one situation."""
    home, config = tmp_path / "home", tmp_path / "config"
    (home / ".aiteam").mkdir(parents=True)
    config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    agents, situation = config / "agents", request.param
    target, elsewhere = agents / NAME, tmp_path / "dotfiles"
    elsewhere.mkdir()
    if situation.startswith("folder-link"):
        if situation == "folder-link-empty":
            agents.symlink_to(elsewhere, target_is_directory=True)
        else:
            agents.symlink_to(tmp_path / "gone", target_is_directory=True)
        yield config, agents, target, elsewhere, None
        return
    agents.mkdir()
    for other in (ROOT / "plugin" / "agents").glob("*.md"):  # everything else installed: only the target varies
        if other.name != NAME:
            (agents / other.name).write_bytes(other.read_bytes())
    keep: Path | None = None
    if situation in ("current", "stale", "users", "unknown"):
        target.write_bytes({"current": SHIPPED, "stale": OLD}.get(situation, MINE))
        keep = target if situation in ("users", "unknown") else None
    elif situation == "file-link":
        (elsewhere / NAME).write_bytes(MINE)
        target.symlink_to(elsewhere / NAME)
        keep = elsewhere / NAME
    elif situation == "same-name-folder":
        target.mkdir()
        (target / "inside.md").write_bytes(MINE)
        keep = target / "inside.md"
    before = keep.read_bytes() if keep is not None and situation != "unknown" else None
    if situation == "unknown":
        before = MINE
        target.chmod(0)
    try:
        yield config, agents, target, keep, before
    finally:
        if situation == "unknown":
            target.chmod(0o644)


def _untouched(keep, before, situation) -> None:
    if situation == "unknown":
        keep.chmod(0o644)
    if isinstance(keep, Path) and before is not None:
        assert keep.read_bytes() == before, "the user's bytes are never changed"
    elif isinstance(keep, Path) and keep.is_dir():
        assert list(keep.iterdir()) == [], "nothing written through a folder link"


def _named(out: str, situation: str, target: Path, agents: Path) -> None:
    """The path is named; a link is named with where it points (managed_paths.describe_link)."""
    where = agents if situation.startswith("folder") else target
    assert str(where) in out, out
    if "link" in situation:
        assert f"{where} -> " in out, out


ASIDE = {"users", "unknown", "file-link", "folder-link-empty", "folder-link-dangling", "same-name-folder"}


@pytest.mark.parametrize("cell", SITUATIONS, indirect=True, ids=SITUATIONS)
def test_install_and_update(cell, capsys, request) -> None:
    config, agents, target, keep, before = cell
    situation = request.node.callspec.id
    installer = _load(ROOT / "install.py", "_matrix_install")
    installer.copy_agent_templates(ROOT)
    out = capsys.readouterr().out
    if situation in ASIDE:
        _untouched(keep, before, situation)
        _named(out, situation, target, agents)
    else:
        assert target.read_bytes() == SHIPPED, "installed, refreshed or left current"


@pytest.mark.parametrize("cell", SITUATIONS, indirect=True, ids=SITUATIONS)
def test_install_check(cell, request) -> None:
    config, agents, target, keep, before = cell
    situation = request.node.callspec.id
    installer = _load(ROOT / "install.py", "_matrix_check")
    label, ok, required = installer._template_check(ROOT, config)
    if situation == "missing":
        assert (ok, required) == (False, True), label
    elif situation in ("unknown", "file-link") or situation.startswith("folder"):
        assert required is False, label
        _named(label, situation, target, agents)
    else:
        assert ok, label


@pytest.mark.parametrize("cell", SITUATIONS, indirect=True, ids=SITUATIONS)
def test_uninstall(cell, capsys, request) -> None:
    config, agents, target, keep, before = cell
    situation = request.node.callspec.id
    uninstaller = _load(ROOT / "scripts" / "uninstall.py", "_matrix_uninstall")
    uninstaller.remove_agent_templates(dry_run=False)
    out = capsys.readouterr().out
    if situation in ("current", "stale"):
        assert not os.path.lexists(target), "the OS's own bytes are removed"
    elif situation in ASIDE:
        _untouched(keep, before, situation)
        _named(out, situation, target, agents)


DIAGNOSED = {"current": "current", "stale": "stale", "users": "modified", "missing": "missing",
             "file-link": "linked", "folder-link-empty": "linked", "folder-link-dangling": "linked",
             "same-name-folder": "modified", "unknown": "unknown"}


@pytest.mark.parametrize("cell", SITUATIONS, indirect=True, ids=SITUATIONS)
def test_diagnosis(cell, request) -> None:
    from aiteam.services.agent_template_registry import installed_template_status

    situation = request.node.callspec.id
    status = installed_template_status()
    assert NAME in status[DIAGNOSED[situation]]["files"] if DIAGNOSED[situation] != "current" else \
        status["counts"]["current"] >= 1, status


@pytest.mark.parametrize("cell", SITUATIONS, indirect=True, ids=SITUATIONS)
def test_e11(cell, request) -> None:
    from aiteam.services.notices.detectors import installed_copies

    config, agents, target, keep, before = cell
    situation = request.node.callspec.id
    diff = installed_copies.compare_sync(installed_copies.source_baseline(), config)
    stale = {row.relative for row in diff.stale}
    skipped = {row.relative for row in diff.skipped}
    assert (f"agents/{NAME}" in stale) is (situation == "stale")
    assert (f"agents/{NAME}" in skipped) is (situation in ("file-link",) or situation.startswith("folder"))
