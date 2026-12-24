"""Codex E13/E16: isolated homes, native trust semantics and persisted recovery."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update
from testlib import use_home

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.event_bus import EventBus
from aiteam.clock import utc_now
from aiteam.hooks import hook_versions
from aiteam.mcp import codex_hooks
from aiteam.services.codex_release import SHARED_MODULES
from aiteam.services.notices import detectors, ledger
from aiteam.services.notices.detectors import DetectContext, NoDataError, run_detectors, selected
from aiteam.services.notices.detectors import codex_copies as copies
from aiteam.services.notices.detectors import codex_trust as trust
from aiteam.storage.connection import close_db, get_session
from aiteam.storage.models import AgentActivityModel, EventModel
from aiteam.storage.repository import StorageRepository

from .conftest import write_json


@pytest.fixture(autouse=True)
def codex_home(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    copies._receipt_at.cache_clear()
    copies._distribution.cache_clear()
    yield home
    copies._receipt_at.cache_clear()
    copies._distribution.cache_clear()


def _context(repo, **updates):
    ctx = DetectContext(host="cc", event="SessionStart", source="startup", session_id="s1", cwd="",
                        project_id="", facts={}, now=utc_now(), repo=repo)
    return replace(ctx, **updates)


STUB = hook_versions.stub_bytes()
STUB_SHA = hashlib.sha256(STUB).hexdigest()


def _install(home, root, content=b"original\n"):
    """A versioned observer (docs/atomic-install-design.md §3.2) of a synthetic adapter source, with its receipt."""
    source = root / copies.ADAPTER_PATH
    source.mkdir(parents=True)
    for name in ("hook.py", *SHARED_MODULES):
        (source / name).write_bytes(content)
    _surface(source)
    (root / copies.STUB_SOURCE).parent.mkdir(parents=True)
    (root / copies.STUB_SOURCE).write_bytes(STUB)
    installed = _switch(home, root)
    write_json(installed / copies.RECEIPT_NAME, {
        "schema": 1, "repo_root": str(root), "files": ["hook.py"], "sha256": {"hook.py": STUB_SHA},
    })
    _manifest(home)
    return source, installed


def _switch(home, root):
    """Install what the source ships now the way the adapter does: the version folder, the stubs, then CURRENT."""
    source = root / copies.ADAPTER_PATH
    surface = source.parent / "surface.py"
    entries, declared = copies._distribution(surface, copies.file_signature(surface))
    release = hook_versions.Release.from_folder(source, sorted(n for n in declared if (source / n).is_file()),
                                                entries, "unknown")
    installed = home / "hooks" / copies.OBSERVER_DIRNAME
    hook_versions.apply(hook_versions.plan(home, installed, release, installed_by="codex"))
    return installed


def _running(installed):
    """The version folder CURRENT names."""
    return installed / hook_versions.VERSIONS / (installed / hook_versions.CURRENT).read_text().strip()


def _surface(source, scripts=("hook.py",), companions=()):
    # Same declarations/derivation as the actual distribution surface. The
    # undefined KIND proves parsing these statements never executes Python.
    rows = ", ".join(f'("{name}", "", 5, None)' for name in scripts)
    (source.parent / "surface.py").write_text(
        f'CODEX_HOOK_SURFACE = [("SessionStart", "", KIND_OBSERVE, [{rows}])]\n'
        'CODEX_HOOK_SCRIPTS = tuple(dict.fromkeys(script for _e, _m, _k, entries in CODEX_HOOK_SURFACE '
        'for script, _a, _t, _l in entries))\n'
        f'CODEX_SUPPORT_MODULES = {companions!r}\n', encoding="utf-8",
    )


def _manifest(home, **fields):
    handler = {"type": "command", "command": f'python3 "{home}/hooks/{copies.OBSERVER_DIRNAME}/hook.py"',
               "timeout": 5, **fields}
    group = {"matcher": "startup", "hooks": [handler]}
    write_json(home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    (home / "config.toml").write_text("", encoding="utf-8")
    return group, handler


def _save_trust(home, group, handler, *, saved=None, enabled=True, index=0):
    key = f"{home / 'hooks.json'}:session_start:0:{index}"
    value = trust.trusted_hash("SessionStart", group, handler) if saved is None else saved
    (home / "config.toml").write_text(
        f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(value)}\n"
        f"enabled = {str(enabled).lower()}\n", encoding="utf-8",
    )


async def test_receipt_baseline_distinguishes_old_modified_missing_and_current(repo, codex_home, tmp_path):
    source, installed = _install(codex_home, tmp_path / "adapter")
    detector = copies.CodexCopiesDetector()
    assert await detector.detect(_context(repo)) == []
    (source / "hook.py").write_bytes(b"upstream\n")
    [old] = await detector.detect(_context(repo))  # the version CURRENT names is not the source's
    assert old.variant == "" and old.params == {"n": 1}
    # Even if the same-named CC hook matches, only the adapter is authoritative.
    cc = tmp_path / "adapter/src/aiteam/hooks"
    (cc / "hook.py").write_bytes(b"original\n")
    assert await detector.detect(_context(repo)) == [old]
    (installed / "hook.py").write_bytes(b"customized\n")  # the entry stub, by the receipt's rule
    found = {hit.variant: hit for hit in await detector.detect(_context(repo))}
    assert set(found) == {"", "modified"} and found[""] == old
    modified = found["modified"]
    (installed / "hook.py").unlink()
    found = {hit.variant: hit for hit in await detector.detect(_context(repo))}
    assert set(found) == {"", "missing"} and found["missing"].key != modified.key
    (installed / "hook.py").write_bytes(STUB)
    # The update switches CURRENT: clear even before its receipt is rewritten.
    _switch(codex_home, tmp_path / "adapter")
    assert await detector.detect(_context(repo)) == []
    (source / "new_companion.py").write_bytes(b"new\n")
    _surface(source, companions=("new_companion.py",))
    [added] = await detector.detect(_context(repo))  # a newly shipped module: the chain is behind
    assert added.variant == "" and added.params == {"n": 1}
    _switch(codex_home, tmp_path / "adapter")
    assert (_running(installed) / "new_companion.py").read_bytes() == b"new\n"
    (installed / "personal.py").write_bytes(b"user-owned\n")
    assert await detector.detect(_context(repo)) == []


async def test_file_io_is_threaded_and_cache_detects_preserved_mtime(repo, codex_home, tmp_path, monkeypatch):
    source, installed = _install(codex_home, tmp_path / "adapter")
    original = copies.read_bounded
    calls = []

    def read(path, limit):
        assert threading.current_thread() is not threading.main_thread()
        calls.append(path)
        return original(path, limit)

    monkeypatch.setattr(copies, "read_bounded", read)
    detector = copies.CodexCopiesDetector()
    await detector.detect(_context(repo))
    first = len(calls)
    await detector.detect(_context(repo))
    assert len(calls) == first
    path = installed / "hook.py"
    before = path.stat()
    path.write_bytes(b"X" + STUB[1:])  # the stub with one byte changed: same length, restored mtime, new ctime
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    [hit] = await detector.detect(_context(repo))
    assert hit.variant == "modified" and len(calls) > first
    assert (source / "hook.py").read_bytes() == b"original\n"


async def test_the_version_folder_is_judged_by_its_manifest_through_current(repo, codex_home, tmp_path):
    """Design §3.10: what hook_versions.current() reports about the folder CURRENT names becomes the variants."""
    _source, installed = _install(codex_home, tmp_path / "adapter")
    detector = copies.CodexCopiesDetector()
    running = _running(installed)
    core = running / "hook_core.py"
    core.write_bytes(b"edited in place\n")
    [modified] = await detector.detect(_context(repo))
    assert modified.variant == "modified" and modified.params == {"n": 1}
    core.unlink()
    [missing] = await detector.detect(_context(repo))
    assert missing.variant == "missing"
    core.write_bytes(b"original\n")
    assert await detector.detect(_context(repo)) == []
    core.chmod(0)
    try:
        [unknown] = await detector.detect(_context(repo))
    finally:
        core.chmod(0o644)
    assert unknown.variant == "unknown" and unknown.params["file"] == str(core)
    pointer = installed / hook_versions.CURRENT
    pointer.write_text("../elsewhere\n")
    [invalid] = await detector.detect(_context(repo))  # every hook call fails; the update refuses it too
    assert invalid.variant == "modified"
    pointer.write_text("no-such-version\n")  # not the source's version, and nothing there: both
    assert {hit.variant: hit.params["n"] for hit in await detector.detect(_context(repo))} == {"": 1, "missing": 1}
    pointer.unlink()  # the stubs stay but nothing is switched: a flat (unswitched) folder is behind
    [flat] = await detector.detect(_context(repo))
    assert flat.variant == ""
    pointer.write_text(f"{running.name}\n")
    assert await detector.detect(_context(repo)) == []


async def test_a_source_tree_older_than_version_folders_is_no_data(repo, codex_home, tmp_path):
    """Without entry_stub.py the receipt's tree installs flat: neither the chain nor the stubs can be judged."""
    _install(codex_home, tmp_path / "adapter")
    (tmp_path / "adapter" / copies.STUB_SOURCE).unlink()
    [run] = await run_detectors(_context(repo), [copies.CodexCopiesDetector()])
    assert run.findings is None


def test_every_problem_current_reports_maps_to_one_variant(codex_home, tmp_path):
    """current() reports each problem with its path and state; E13 maps the state, never the wording."""
    _source, installed = _install(codex_home, tmp_path / "adapter")
    running = _running(installed)

    def judged() -> dict:
        status = hook_versions.current(codex_home, installed, known=["hook.py"])
        return {problem.path: copies._variant(problem) for problem in status.problems}

    (running / "hook_core.py").write_bytes(b"x\n")
    (running / "user_notice.py").unlink()
    (installed / "hook.py").write_bytes(b"not a stub\n")  # the user's file under an entry name: kept, no problem
    assert judged() == {running / "hook_core.py": "modified", running / "user_notice.py": "missing"}
    assert [note.path for note in hook_versions.current(codex_home, installed).kept] == [installed / "hook.py"]
    (installed / "hook.py").unlink()  # an entry without its stub: the receipt's rule judges it (_hook_rows)
    (running / "user_notice.py").symlink_to(tmp_path / "elsewhere.py")
    assert judged() == {running / "hook_core.py": "modified", running / "user_notice.py": "modified",
                        installed / "hook.py": "missing"}
    manifest = running / hook_versions.MANIFEST
    manifest.write_text("{}")  # there but unusable: the update refuses the folder (its entries are unknown)
    assert judged() == {manifest: "modified"}
    manifest.unlink()  # not there: the update writes it again
    assert judged() == {manifest: "missing"}
    shutil.rmtree(running)
    assert judged() == {running: "missing"}
    (installed / hook_versions.CURRENT).chmod(0)
    try:
        assert judged() == {installed / hook_versions.CURRENT: "unknown"}
    finally:
        (installed / hook_versions.CURRENT).chmod(0o644)


async def test_a_version_folder_edit_that_keeps_size_and_mtime_is_still_seen(repo, codex_home, tmp_path):
    """The cache keys on CURRENT and every file of the folder it names, ctime included."""
    _source, installed = _install(codex_home, tmp_path / "adapter")
    detector = copies.CodexCopiesDetector()
    assert await detector.detect(_context(repo)) == []
    path = _running(installed) / "hook_core.py"
    before = path.stat()
    path.write_bytes(b"Original\n")  # same length, restored mtime, different ctime
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    [hit] = await detector.detect(_context(repo))
    assert hit.variant == "modified"


@pytest.mark.parametrize("retired", [True, False], ids=["retired-from-surface", "declared-source-missing"])
async def test_deleted_source_does_not_hide_other_stale_copies(repo, codex_home, tmp_path, retired):
    source, installed = _install(codex_home, tmp_path / "adapter")
    (source / "hook.py").unlink()
    if retired:
        _surface(source, scripts=())
    (source / "hook_core.py").write_bytes(b"upgrade\n")
    detector = copies.CodexCopiesDetector()
    runs = await run_detectors(_context(repo), [detector])
    assert runs[0].findings is not None
    # The chain is behind either way (the release lost a file and changed another); the entry stub that
    # stays at the root is retired, or its source is declared but gone.
    expected = {"": 1, "retired": 1} if retired else {"": 1, "source_missing": 1}
    assert {hit.variant: hit.params["n"] for hit in runs[0].findings} == expected
    await ledger.apply_runs(repo, runs, utc_now(), host="cc")
    persisted, _ = await repo.list_notices(statuses=("active",), catalog_ids=detector.catalog_ids)
    assert {row.variant: row.params["n"] for row in persisted} == expected
    if retired:
        (installed / "hook.py").write_bytes(b"custom\n")
        assert {hit.variant: hit.params["n"] for hit in await detector.detect(_context(repo))} == {
            "": 1, "modified": 1,
        }
        (installed / "hook.py").unlink()
        assert "retired" in {hit.variant for hit in await detector.detect(_context(repo))}
        write_json(codex_home / "hooks.json", {"hooks": {}})
    else:
        (source / "hook.py").write_bytes(b"original\n")
    _switch(codex_home, tmp_path / "adapter")
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    assert (await repo.list_notices(statuses=("active",), catalog_ids=detector.catalog_ids))[1] == 0


async def test_only_declared_distribution_files_are_part_of_the_release(repo, codex_home, tmp_path):
    source, _ = _install(codex_home, tmp_path / "adapter")
    detector = copies.CodexCopiesDetector()
    assert await detector.detect(_context(repo)) == []
    (source / "developer_helper.py").write_bytes(b"not distributed\n")
    assert await detector.detect(_context(repo)) == []
    _surface(source, companions=("developer_helper.py",))
    [hit] = await detector.detect(_context(repo))  # declared now: a release with it is another version
    assert hit.variant == "" and hit.params == {"n": 1}


def test_distribution_ast_matches_the_actual_installer_set():
    root = Path(__file__).resolve().parents[3]
    surface_path = root / "plugin/harness/codex/surface.py"
    spec = importlib.util.spec_from_file_location("notice_surface_parity", surface_path)
    surface = importlib.util.module_from_spec(spec)
    # The known checkout fixture is safe to load in this parity test; the
    # production detector only parses the receipt-selected repo using AST.
    exec(compile(surface_path.read_bytes(), str(surface_path), "exec"), surface.__dict__)
    expected = frozenset((*surface.CODEX_HOOK_SCRIPTS, *surface.CODEX_SUPPORT_MODULES,
                          "hook_core.py", "user_notice.py"))
    entries, files = copies._distribution(surface_path, copies.file_signature(surface_path))
    assert files == expected and entries == tuple(surface.CODEX_HOOK_SCRIPTS)


def _real_adapter(tmp_path, name):
    """(the real adapter module, a temporary copy of this checkout's Codex source tree to install from)."""
    root = Path(__file__).resolve().parents[3]
    source = tmp_path / "real-adapter-source"
    shutil.copytree(root / "plugin/harness/codex", source / "plugin/harness/codex",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(root / "pyproject.toml", source / "pyproject.toml")
    (source / copies.STUB_SOURCE).parent.mkdir(parents=True)
    shutil.copy2(root / copies.STUB_SOURCE, source / copies.STUB_SOURCE)  # a checkout ships its entry stub
    spec = importlib.util.spec_from_file_location(name, root / "scripts/codex_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter, source


@pytest.mark.parametrize("customized", [False, True], ids=["retired-original", "retired-customized"])
async def test_real_adapter_updates_keep_retired_notice_tracked(repo, codex_home, tmp_path, customized):
    import ast
    import asyncio

    adapter, source = _real_adapter(tmp_path, "notice_retired_adapter")
    await asyncio.to_thread(adapter.install, source, codex_home, Path(sys.executable), dry_run=False, hooks_only=True)
    installed = codex_home / "hooks" / copies.OBSERVER_DIRNAME
    name = "channel_unread_codex.py"
    old_digest = hashlib.sha256((installed / name).read_bytes()).hexdigest()
    assert old_digest == STUB_SHA  # the root holds the entry stub; the entry itself is in the version folder
    manifest_before = (codex_home / "hooks.json").read_bytes()

    # Retire the final real handler from the source surface without renumbering
    # the other events. This mutates only the temporary installation source.
    surface_path = source / "plugin/harness/codex/surface.py"
    source_text = surface_path.read_text()
    tree = ast.parse(source_text)
    surface = next(node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                   and isinstance(node.target, ast.Name) and node.target.id == "CODEX_HOOK_SURFACE")
    retired = next(row for row in surface.elts if ast.literal_eval(row.elts[0]) == "UserPromptSubmit")
    lines = source_text.splitlines(keepends=True)
    surface_path.write_text("".join(lines[:retired.lineno - 1] + lines[retired.end_lineno:]))
    (source / copies.ADAPTER_PATH / name).unlink()
    if customized:
        (installed / name).write_bytes(b"# user customization that an update must keep\n")
    actual_bytes = (installed / name).read_bytes()
    detector = copies.CodexCopiesDetector()
    found = {hit.variant: hit for hit in await detector.detect(_context(repo))}
    variant = "modified" if customized else "retired"
    assert set(found) == {"", variant}  # the installed version still ships the retired entry: behind too
    before = found[variant]
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")

    for _ in range(2):
        preview = await asyncio.to_thread(adapter.preview_update, source, codex_home)
        assert not any(item["path"] == str(installed / name) for item in preview["targets"])
        await asyncio.to_thread(adapter.apply_update, source, codex_home, expected_preview=preview)
        assert await detector.detect(_context(repo)) == [before]
        receipt = json.loads((installed / copies.RECEIPT_NAME).read_text())
        assert name not in receipt["files"]
        assert receipt["retired_files"] == [name]
        assert receipt["retired_sha256"] == {name: old_digest}
        assert (installed / name).read_bytes() == actual_bytes
        assert (codex_home / "hooks.json").read_bytes() == manifest_before
        await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
        assert (await repo.get_notice(before.key)).status == "active"

    # Deleting only the obsolete stub leaves an executable declaration.
    (installed / name).unlink()
    [declaration] = await detector.detect(_context(repo))
    assert declaration.variant == "retired"
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    assert (await repo.get_notice(declaration.key)).status == "active"
    (codex_home / "hooks.json").unlink()
    [unknown] = await run_detectors(_context(repo), [detector])
    assert unknown.findings is None
    await ledger.apply_runs(repo, [unknown], utc_now(), host="cc")
    assert (await repo.get_notice(declaration.key)).status == "active"
    manifest = json.loads(manifest_before)
    manifest["hooks"].pop("UserPromptSubmit")
    write_json(codex_home / "hooks.json", manifest)
    assert await detector.detect(_context(repo)) == []
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    assert (await repo.get_notice(declaration.key)).status == "cleared"


# ---------------------------------------------------------------------------
# Role files (task 0daeae48): the receipt's ``agents`` decide what is the adapter's
# ---------------------------------------------------------------------------


def _install_roles(home, root, **roles):
    """Role files shipped by the adapter source and installed with a receipt entry, as the adapter does."""
    source = root / copies.AGENT_SOURCE
    source.mkdir(parents=True)
    installed = home / copies.AGENTS_DIRNAME
    installed.mkdir()
    for name, content in roles.items():
        (source / f"{name}.toml").write_bytes(content)
        (installed / f"{name}.toml").write_bytes(content)
    receipt_path = home / "hooks" / copies.OBSERVER_DIRNAME / copies.RECEIPT_NAME
    receipt = json.loads(receipt_path.read_text())
    receipt.update(agents={f"{name}.toml": hashlib.sha256(content).hexdigest() for name, content in roles.items()},
                   retired_agents={})
    write_json(receipt_path, receipt)
    return source, installed


async def _persisted(repo, detector):
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    rows, _ = await repo.list_notices(statuses=("active",), catalog_ids=detector.catalog_ids)
    return {row.variant: row.params["n"] for row in rows}


async def test_role_files_are_judged_by_the_receipt(repo, codex_home, tmp_path):
    root = tmp_path / "adapter"
    _install(codex_home, root)
    source, installed = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    detector = copies.CodexCopiesDetector()
    assert await detector.detect(_context(repo)) == []
    (source / "reviewer.toml").write_bytes(b"reviewer v2\n")  # the adapter now ships a newer role
    [stale] = await detector.detect(_context(repo))
    assert stale.variant == "" and stale.params == {"n": 1}
    assert await _persisted(repo, detector) == {"": 1}
    (installed / "reviewer.toml").write_bytes(b"my own reviewer rules\n")
    [modified] = await detector.detect(_context(repo))
    assert modified.variant == "modified"
    (installed / "reviewer.toml").unlink()
    [missing] = await detector.detect(_context(repo))
    assert missing.variant == "missing"
    (installed / "reviewer.toml").symlink_to(tmp_path / "dotfiles-reviewer.toml")  # the user's arrangement
    assert await detector.detect(_context(repo)) == []
    (installed / "reviewer.toml").unlink()
    (installed / "reviewer.toml").write_bytes(b"reviewer v2\n")
    assert await _persisted(repo, detector) == {}  # cleared once the copy matches
    (source / "builder.toml").write_bytes(b"builder v1\n")  # newly shipped, not installed yet
    [added] = await detector.detect(_context(repo))
    assert added.variant == "missing" and added.params == {"n": 1}
    (installed / "builder.toml").write_bytes(b"the user's own builder\n")  # not in the receipt: the user's
    (installed / "personal.toml").write_bytes(b"unrelated\n")
    assert await detector.detect(_context(repo)) == []


async def test_roles_in_a_linked_agents_folder_are_the_users_as_the_adapter_says(repo, codex_home, tmp_path):
    """Review round 7: the adapter skips roles at or under a link, so E13 must not report them missing."""
    root = tmp_path / "adapter"
    _install(codex_home, root)
    source, installed = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    shared = tmp_path / "dotfiles-agents"
    os.rename(installed, shared)
    installed.symlink_to(shared, target_is_directory=True)
    (shared / "reviewer.toml").unlink()  # recorded, gone from the linked folder
    (source / "builder.toml").write_bytes(b"builder v1\n")  # shipped, never installed there
    assert await copies.CodexCopiesDetector().detect(_context(repo)) == []


async def test_an_oversized_role_file_is_skipped_or_named_never_blanking_the_rest(repo, codex_home, tmp_path):
    """Review round 8: one huge file under a role name must not turn the whole comparison into no data."""
    root = tmp_path / "adapter"
    source, _hooks = _install(codex_home, root)
    roles_source, roles = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    (source / "hook.py").write_bytes(b"upstream\n")  # a stale hook the user must still hear about
    (roles_source / "builder.toml").write_bytes(b"builder v1\n")
    huge = b"#" * (copies._MAX_SCRIPT_BYTES + 1)
    (roles / "builder.toml").write_bytes(huge)  # shipped name, never recorded: the user's, not read
    found = {hit.variant: hit.params["n"] for hit in await copies.CodexCopiesDetector().detect(_context(repo))}
    assert found == {"": 1}
    (roles / "reviewer.toml").write_bytes(huge)  # recorded, replaced by something no role is: cannot be determined
    found = {hit.variant: hit.params["n"] for hit in await copies.CodexCopiesDetector().detect(_context(repo))}
    assert found == {"": 1, "unknown": 1}


async def test_an_unreadable_role_is_named_and_the_hooks_are_still_compared(repo, codex_home, tmp_path):
    """Final review: a recorded role file that cannot be read is named on its own; the hook copy that
    drifted in the same round is still reported, instead of the whole comparison turning into no data."""
    root = tmp_path / "adapter"
    source, _hooks = _install(codex_home, root)
    _roles_source, roles = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    (source / "hook.py").write_bytes(b"upstream\n")
    (roles / "reviewer.toml").chmod(0)
    try:
        hits = await copies.CodexCopiesDetector().detect(_context(repo))
    finally:
        (roles / "reviewer.toml").chmod(0o644)
    assert {hit.variant: hit.params["n"] for hit in hits} == {"": 1, "unknown": 1}
    assert await _persisted(repo, copies.CodexCopiesDetector()) == {"": 1}  # readable again: only the hook


async def test_every_copy_that_cannot_be_determined_is_named(repo, codex_home, tmp_path):
    """The unknown variant names each file, not only how many: the user line one, the model note all."""
    from aiteam.services.notices.catalog import CATALOG, render_entry

    root = tmp_path / "adapter"
    _source, hooks = _install(codex_home, root)
    _roles_source, roles = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    unreadable = [roles / "reviewer.toml", hooks / "hook.py"]
    for path in unreadable:
        path.chmod(0)
    try:
        [hit] = [h for h in await copies.CodexCopiesDetector().detect(_context(repo)) if h.variant == "unknown"]
    finally:
        for path in unreadable:
            path.chmod(0o644)
    assert hit.params["n"] == 2 and sorted(hit.params["files"].split("\n")) == sorted(map(str, unreadable))
    shown = render_entry(CATALOG["codex_copy_stale"], variant="unknown", language="zh", host="codex",
                         params=hit.params, entrypoint="cli")
    assert all(str(path) in shown.model for path in unreadable)
    assert hit.params["file"][-12:] in shown.plain


async def test_a_retired_role_still_installed_is_reported(repo, codex_home, tmp_path):
    root = tmp_path / "adapter"
    _install(codex_home, root)
    source, installed = _install_roles(codex_home, root, reviewer=b"reviewer\n", sre=b"sre\n")
    (source / "sre.toml").unlink()  # the adapter stopped shipping it; update keeps the copy
    detector = copies.CodexCopiesDetector()
    [retired] = await detector.detect(_context(repo))
    assert retired.variant == "retired" and retired.params == {"n": 1}
    (installed / "sre.toml").unlink()  # a role file has no registration: gone means done
    assert await detector.detect(_context(repo)) == []


@pytest.mark.parametrize("damage", ["not_a_dict", "unsafe_name", "bad_hash", "overlap"], ids=str)
async def test_invalid_role_receipt_is_no_data(repo, codex_home, tmp_path, damage):
    root = tmp_path / "adapter"
    _, hooks = _install(codex_home, root)
    _install_roles(codex_home, root, reviewer=b"reviewer\n")
    path = hooks / copies.RECEIPT_NAME
    receipt = json.loads(path.read_text())
    if damage == "not_a_dict":
        receipt["agents"] = ["reviewer.toml"]
    elif damage == "unsafe_name":
        receipt["agents"] = {"../reviewer.toml": "1" * 64}
    elif damage == "bad_hash":
        receipt["agents"] = {"reviewer.toml": "x"}
    else:
        receipt["retired_agents"] = dict(receipt["agents"])
    write_json(path, receipt)
    [run] = await run_detectors(_context(repo), [copies.CodexCopiesDetector()])
    assert run.findings is None


async def test_the_real_adapter_update_clears_a_stale_role(repo, codex_home, tmp_path):
    """Install with the real adapter, ship a newer role, update: E13 reports it, then clears."""
    import asyncio

    adapter, source = _real_adapter(tmp_path, "notice_role_adapter")
    await asyncio.to_thread(adapter.install, source, codex_home, Path(sys.executable), dry_run=False, hooks_only=True)
    detector = copies.CodexCopiesDetector()
    assert await detector.detect(_context(repo)) == []
    role = source / copies.AGENT_SOURCE / "reviewer.toml"
    role.write_bytes(role.read_bytes() + b"# a newer release\n")
    [stale] = await detector.detect(_context(repo))
    assert stale.variant == "" and stale.params == {"n": 1}
    preview = await asyncio.to_thread(adapter.preview_update, source, codex_home)
    await asyncio.to_thread(adapter.apply_update, source, codex_home, expected_preview=preview)
    assert (codex_home / "agents" / "reviewer.toml").read_bytes() == role.read_bytes()
    assert await detector.detect(_context(repo)) == []


async def test_a_receipt_replaced_mid_inspection_is_never_cached_as_current(repo, codex_home, tmp_path,
                                                                            monkeypatch):
    """An update lands right after the receipt was read: no result of the old receipt under the new one."""
    root = tmp_path / "adapter"
    _install(codex_home, root)
    source, _installed = _install_roles(codex_home, root, reviewer=b"reviewer v1\n")
    (source / "reviewer.toml").write_bytes(b"reviewer v2\n")  # old receipt: reviewer is behind
    original = copies._receipt_at
    landed = []

    def read_then_update(path, signature):
        receipt = original(path, signature)
        if not landed:
            landed.append(True)
            write_json(path, {**receipt, "agents": {}})  # new receipt: the adapter claims no role
        return receipt

    read_then_update.cache_clear = original.cache_clear  # the fixture clears the cache at teardown
    monkeypatch.setattr(copies, "_receipt_at", read_then_update)
    detector = copies.CodexCopiesDetector()
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None, "observed mid-update: no data"
    assert await detector.detect(_context(repo)) == [], "the new receipt claims no role: nothing to report"


async def test_a_retired_role_shipped_again_keeps_the_receipt_tables_apart(repo, codex_home, tmp_path):
    """Real adapter: retire a role, ship it again; agents and retired_agents never share a name."""
    import asyncio

    adapter, source = _real_adapter(tmp_path, "notice_reship_adapter")
    await asyncio.to_thread(adapter.install, source, codex_home, Path(sys.executable), dry_run=False, hooks_only=True)
    role = source / copies.AGENT_SOURCE / "reviewer.toml"
    shipped = role.read_bytes()
    receipt_path = codex_home / "hooks" / copies.OBSERVER_DIRNAME / copies.RECEIPT_NAME
    for step in ("retire", "ship again"):
        if step == "retire":
            role.unlink()
        else:
            role.write_bytes(shipped)
        preview = await asyncio.to_thread(adapter.preview_update, source, codex_home)
        await asyncio.to_thread(adapter.apply_update, source, codex_home, expected_preview=preview)
        receipt = json.loads(receipt_path.read_text())
        assert not set(receipt["agents"]) & set(receipt["retired_agents"]), step
    assert "reviewer.toml" in receipt["agents"] and receipt["retired_agents"] == {}
    [run] = await run_detectors(_context(repo), [copies.CodexCopiesDetector()])
    assert run.findings == []


@pytest.mark.parametrize("damage", ["bad_hash", "unsafe_name", "overlap", "wrong_type"], ids=str)
async def test_invalid_retired_receipt_is_no_data(repo, codex_home, tmp_path, damage):
    _, installed = _install(codex_home, tmp_path / "adapter")
    path = installed / copies.RECEIPT_NAME
    receipt = json.loads(path.read_text())
    receipt.update(retired_files=["old.py"], retired_sha256={"old.py": "1" * 64})
    if damage == "bad_hash":
        receipt["retired_sha256"] = {}
    elif damage == "unsafe_name":
        receipt["retired_files"] = ["../old.py"]
    elif damage == "overlap":
        receipt["retired_files"] = ["hook.py"]
        receipt["retired_sha256"] = {"hook.py": receipt["sha256"]["hook.py"]}
    else:
        receipt["retired_files"] = [{}]
    write_json(path, receipt)
    with pytest.raises(NoDataError):
        await copies.CodexCopiesDetector().detect(_context(repo))


@pytest.mark.parametrize("shape", ["relative", "env-wrapper"], ids=str)
async def test_uncertain_retired_registration_cannot_clear_ledger(repo, codex_home, tmp_path, shape):
    source, installed = _install(codex_home, tmp_path / "adapter")
    (source / "hook.py").unlink()
    _surface(source, scripts=())
    detector = copies.CodexCopiesDetector()
    [before] = [hit for hit in await detector.detect(_context(repo)) if hit.variant == "retired"]
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    (installed / "hook.py").unlink()
    command = "python3 hook.py" if shape == "relative" else f'env python3 "{installed / "hook.py"}"'
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [{
        "hooks": [{"type": "command", "command": command}],
    }]}})
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None
    await ledger.apply_runs(repo, [run], utc_now(), host="cc")
    assert (await repo.get_notice(before.key)).status == "active"


@pytest.mark.parametrize("damage", ["receipt_missing", "receipt_json", "receipt_schema", "traversal",
                                    "source_empty"], ids=str)
async def test_missing_or_unsafe_evidence_never_means_healthy(repo, codex_home, tmp_path, damage):
    source, installed = _install(codex_home, tmp_path / "adapter")
    detector = copies.CodexCopiesDetector()
    receipt_path = installed / copies.RECEIPT_NAME
    if damage == "receipt_missing":
        receipt_path.unlink()
    elif damage == "receipt_json":
        receipt_path.write_text("{")
    elif damage in {"receipt_schema", "traversal"}:
        receipt = json.loads(receipt_path.read_text())
        if damage == "receipt_schema":
            receipt["schema"] = 2
        else:
            receipt["files"] = ["../private.py"]
        write_json(receipt_path, receipt)
    else:
        for path in source.iterdir():
            path.unlink()
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None


async def test_a_hook_replaced_by_a_link_is_the_users_and_the_rest_is_still_compared(repo, codex_home, tmp_path):
    """Design §10.4 B: a linked hook is the user's arrangement (E13 does not report it, the update names it and
    refuses); it no longer turns the whole comparison into no data, so a drifted hook beside it is reported."""
    source, installed = _install(codex_home, tmp_path / "adapter")
    (installed / "hook.py").unlink()
    (installed / "hook.py").symlink_to(source / "hook.py")
    assert await copies.CodexCopiesDetector().detect(_context(repo)) == []
    (source / "hook_core.py").write_bytes(b"upstream\n")
    found = {hit.variant: hit.params["n"] for hit in await copies.CodexCopiesDetector().detect(_context(repo))}
    assert found == {"": 1}


def test_trust_hash_normalizes_host_defaults_without_hashing_script_body():
    command = {"type": "command", "command": "python3 /tmp/hook.py"}
    group = {"hooks": [command]}
    baseline = trust.trusted_hash("SessionStart", group, command)
    explicit = {**command, "timeout": 600, "async": False, "additionalContextLimit": 2500}
    assert trust.trusted_hash("SessionStart", {"matcher": None}, explicit) == baseline
    assert trust.trusted_hash("SessionStart", {}, {**command, "commandWindows": "other"}) == baseline
    assert trust.trusted_hash("SessionStart", {}, {**command, "timeout": 5}) != baseline
    assert trust.trusted_hash("SessionStart", {"matcher": "startup"}, command) != baseline
    assert trust.trusted_hash("Stop", {"matcher": "ignored"}, command) == trust.trusted_hash("Stop", {}, command)
    assert trust.trusted_hash("SessionEnd", {}, {**command, "timeout": 99}) == trust.trusted_hash(
        "SessionEnd", {}, {**command, "timeout": 3})
    assert trust.trusted_hash("SessionEnd", {}, command) == trust.trusted_hash(
        "SessionEnd", {}, {**command, "timeout": 1})
    assert trust.trusted_hash("SessionStart", {}, {**command, "additionalContextLimit": 0}) != baseline
    assert trust.trusted_hash("Stop", {}, {**command, "additionalContextLimit": 0}) == trust.trusted_hash(
        "Stop", {}, command)
    assert trust.trusted_hash("SessionStart", {}, {**command, "commandWindows": "windows"}, windows=True) != baseline


def test_trust_hash_matches_independent_native_rust_golden():
    # Generated offline by running the official Rust serde definitions,
    # hook_hash and version_for_toml at 0a2eb4696c26ac33204bcd255721ab30220a4774.
    # toml 0.9.11 / serde 1.0.228 / serde_json 1.0.149 / sha2 0.10.9.
    # This literal must not be regenerated by the Python implementation.
    handler = {"type": "command", "command": "python3 /tmp/hook.py", "timeout": 5}
    assert trust.trusted_hash("SessionStart", {"matcher": "startup"}, handler) == (
        "sha256:6bbce890235652dabdab4794e855e084dd2c0fa632f0d959d760b479d32cf23a"
    )
    assert trust.trusted_hash("SessionStart", {}, {
        "type": "command", "command": "python3 /tmp/hook.py", "commandWindows": "ignored",
    }) == "sha256:a077d8e9f6b59dd3d156ad5bb95f6f4d7bc5d58f78c1b6c931b30a1d9a697760"
    assert trust.trusted_hash("UserPromptSubmit", {"matcher": "ignored"}, {
        **handler, "timeout": 0, "additionalContextLimit": 0,
    }) == "sha256:985cec642a76371242186b4c2057d480fedd0f866e287bcb2e39da5cefa9f59f"
    assert trust.trusted_hash("SessionStart", {"matcher": "startup"}, {
        **handler, "command": "python3 /tmp/提示.py", "statusMessage": "检查中",
    }) == "sha256:f1504f5ae6f6ad5fc613e95f41a2083720a5de35f162e67d3d9c52f7af8577ac"


def test_a_call_to_the_service_is_hashed_as_the_codex_sources_say():
    """No recorded approval of an mcp_tool handler exists to compare with, so the text that Codex hashes is
    written out by hand here from its releases 0.149.0 and 0.180.0: TOML leaves out what is absent, keys are
    sorted at every level, the timeout has its default filled in, a Stop hook has no matcher."""
    fields = {"tool_name": "${tool_name}", "session_id": "${session_id}"}
    handler = {"type": "mcp_tool", "server": "ai-team-os", "tool": "os_hook_event", "input": fields, "timeout": 5}
    for event, group, declaration, hashed in (
        ("PreToolUse", {"matcher": "*"}, handler,
         '{"event_name":"pre_tool_use","hooks":[{"input":{"session_id":"${session_id}","tool_name":"${tool_name}"},'
         '"server":"ai-team-os","timeout":5,"tool":"os_hook_event","type":"mcp_tool"}],"matcher":"*"}'),
        ("Stop", {"matcher": "ignored"}, {"type": "mcp_tool", "server": "s", "tool": "t", "statusMessage": "检查中"},
         '{"event_name":"stop","hooks":[{"input":{},"server":"s","statusMessage":"检查中","timeout":600,"tool":"t",'
         '"type":"mcp_tool"}]}'),
    ):
        assert trust.trusted_hash(event, group, declaration) == "sha256:" + hashlib.sha256(hashed.encode()).hexdigest()


@pytest.mark.parametrize(("event", "extra"), [
    ("PreToolUse", {"additionalContextLimit": 2500}), ("PreToolUse", {"onFailure": "block"}),
    ("PreToolUse", {"includeWorkspaceRoots": True}), ("PreToolUse", {"input": {"count": 1}}),
    ("PreToolUse", {"input": {"nested": {"a": "b"}}}), ("PreToolUse", {"tool": " "}), ("SessionEnd", {}),
], ids=["limit", "on-failure", "roots", "number", "nested", "blank-tool", "event-without-calls"])
def test_a_call_whose_hash_depends_on_the_codex_release_is_not_judged(event, extra):
    handler = {"type": "mcp_tool", "server": "ai-team-os", "tool": "os_hook_event", "input": {}, "timeout": 5, **extra}
    with pytest.raises(trust.UnsupportedDeclarationError):
        trust.trusted_hash(event, {}, handler)


async def test_the_calls_to_the_service_are_judged_by_the_users_approval(repo, codex_home):
    """What an installation registers: six calls and one command, each approved on its own."""
    _manifest(codex_home)
    document = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))
    document["hooks"] |= {event: [{"hooks": [codex_hooks.handler(event)]}] for event in codex_hooks.EVENTS}
    write_json(codex_home / "hooks.json", document)

    def approve(*left_out):
        prefix = f"{codex_home / 'hooks.json'}:"
        lines = [f"[hooks.state.{json.dumps(prefix + trust._EVENTS[event] + ':0:0')}]\n"
                 f"trusted_hash = {json.dumps(trust.trusted_hash(event, groups[0], groups[0]['hooks'][0]))}\n"
                 for event, groups in document["hooks"].items() if event not in left_out]
        (codex_home / "config.toml").write_text("".join(lines), encoding="utf-8")

    detector = trust.CodexTrustDetector()
    approve(*codex_hooks.EVENTS)  # an update changed the six; the command is approved as before
    [finding] = await detector.detect(_context(repo))
    assert finding.catalog_id == "codex_untrusted" and finding.variant == ""
    approve("Stop")
    assert [found.variant for found in await detector.detect(_context(repo))] == [""]
    approve()
    assert await detector.detect(_context(repo)) == []


async def test_trust_wildcard_in_real_adapter_shape_is_supported(repo, codex_home):
    group, handler = _manifest(codex_home)
    group["matcher"] = "*"
    write_json(codex_home / "hooks.json", {"hooks": {"PreToolUse": [group]}})
    key = f"{codex_home / 'hooks.json'}:pre_tool_use:0:0"
    digest = trust.trusted_hash("PreToolUse", group, handler)
    (codex_home / "config.toml").write_text(
        f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(digest)}\n", encoding="utf-8",
    )
    assert await trust.CodexTrustDetector().detect(_context(repo)) == []


async def test_source_hook_trust_is_still_checked_when_the_receipt_is_unusable(repo, codex_home):
    _manifest(codex_home)
    (codex_home / "hooks" / copies.OBSERVER_DIRNAME / copies.RECEIPT_NAME).mkdir(parents=True)
    [finding] = await trust.CodexTrustDetector().detect(_context(repo))
    assert finding.catalog_id == "codex_untrusted" and finding.variant == ""


async def test_trust_missing_modified_trusted_and_positional_identity(repo, codex_home):
    group, handler = _manifest(codex_home)
    detector = trust.CodexTrustDetector()
    [untrusted] = await detector.detect(_context(repo))
    assert untrusted.variant == ""
    _save_trust(codex_home, group, handler, saved="sha256:old")
    assert await detector.detect(_context(repo)) == [untrusted]
    _save_trust(codex_home, group, handler)
    assert await detector.detect(_context(repo)) == []
    # Moving the handler invalidates its positional key, even with identical command.
    unrelated = {"type": "command", "command": "python3 /tmp/personal.py"}
    group["hooks"].insert(0, unrelated)
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    [moved] = await detector.detect(_context(repo))
    assert moved.key != untrusted.key
    _save_trust(codex_home, group, handler, index=1)
    assert await detector.detect(_context(repo)) == []


@pytest.mark.parametrize(("canonical", "legacy", "disabled"), [
    (False, None, True), (False, True, True), (True, False, False), (None, False, True), (None, True, False),
], ids=["current-off", "current-off-overrides-alias-on", "current-on-overrides-alias-off", "legacy-off", "legacy-on"])
async def test_hooks_feature_toggle_precedence_preserves_existing_notice(repo, codex_home, canonical, legacy, disabled):
    _manifest(codex_home)
    detector = trust.CodexTrustDetector()
    [strong] = await detector.detect(_context(repo))
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    fields = "[features]\n"
    for name, value in (("hooks", canonical), ("codex_hooks", legacy)):
        if value is not None:
            fields += f"{name} = {str(value).lower()}\n"
    (codex_home / "config.toml").write_text(fields, encoding="utf-8")
    runs = await run_detectors(_context(repo), [detector])
    assert (runs[0].findings is None) is disabled
    if not disabled:
        assert runs[0].findings == [strong]
    await ledger.apply_runs(repo, runs, utc_now(), host="cc")
    assert (await repo.get_notice(strong.key)).status == "active"


@pytest.mark.parametrize("relative", [False, True], ids=["absolute-alias", "relative-alias"])
async def test_explicit_home_alias_uses_canonical_trust_keys(repo, codex_home, tmp_path, monkeypatch, relative):
    alias = tmp_path / "codex-alias"
    alias.symlink_to(codex_home, target_is_directory=True)
    group, handler = _manifest(alias)
    canonical = codex_home.resolve()
    _save_trust(canonical, group, handler)  # native key is canonical; command still uses the alias
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_HOME", alias.name if relative else str(alias))
    assert await trust.CodexTrustDetector().detect(_context(repo)) == []
    assert copies.codex_home() == canonical


@pytest.mark.parametrize("configured", [False, True], ids=["unset", "configured"])
async def test_the_default_link_is_keyed_by_whether_codex_home_is_configured(repo, codex_home, tmp_path,
                                                                             monkeypatch, configured):
    # The same link at the default location: native keeps it as spelled when CODEX_HOME is
    # unset and canonicalizes it when CODEX_HOME names it, so trust is keyed differently.
    home = tmp_path / "native-user-home"
    home.mkdir()
    alias = home / ".codex"
    alias.symlink_to(codex_home, target_is_directory=True)
    group, handler = _manifest(alias)
    native_key_root = codex_home.resolve() if configured else alias
    _save_trust(native_key_root, group, handler)
    use_home(monkeypatch, home)
    if configured:
        monkeypatch.setenv("CODEX_HOME", str(alias))
    else:
        monkeypatch.delenv("CODEX_HOME")
    assert copies.codex_home() == native_key_root
    assert await trust.CodexTrustDetector().detect(_context(repo)) == []


@pytest.mark.parametrize("detector", [copies.CodexCopiesDetector, trust.CodexTrustDetector],
                         ids=["copies", "trust"])
async def test_a_codex_home_that_cannot_be_resolved_is_no_data(repo, monkeypatch, detector):
    # "~user" naming no user cannot be expanded (a RuntimeError on POSIX): no data, not a failure.
    monkeypatch.setenv("CODEX_HOME", "  ~qf2-no-such-user/codex  ")
    with pytest.raises(NoDataError):
        await detector().detect(_context(repo))


@pytest.mark.parametrize("kind", ["missing", "file", "tilde-missing"], ids=str)
def test_invalid_explicit_home_is_no_data(tmp_path, monkeypatch, kind):
    path = tmp_path / "invalid-home"
    if kind == "file":
        path.write_text("not a directory")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", "~/invalid-home" if kind == "tilde-missing" else str(path))
    with pytest.raises(NoDataError):
        copies.codex_home()


async def test_other_homes_and_disabled_hooks_are_not_missing_trust(repo, codex_home):
    group, handler = _manifest(codex_home)
    _save_trust(codex_home, group, handler, saved="sha256:old", enabled=False)
    assert await trust.CodexTrustDetector().detect(_context(repo)) == []
    handler["command"] = "python3 /another/codex/hooks/ai-team-os-observer/hook.py"
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    with pytest.raises(NoDataError):
        await trust.CodexTrustDetector().detect(_context(repo))


def test_ownership_is_the_executed_script_not_an_arbitrary_argument(codex_home):
    installed = codex_home / "hooks" / copies.OBSERVER_DIRNAME
    script = str(installed / "hook.py")
    assert trust.adapter_hook(f'python3 "{script}" --optional arg', installed)
    assert not trust.adapter_hook(f'echo "{script}"', installed)
    assert not trust.adapter_hook(f'python3 /other/program.py --input "{script}"', installed)
    with pytest.raises(trust.UnsupportedDeclarationError):
        trust.adapter_hook(f'env python3 "{script}"', installed)


@pytest.mark.parametrize("suffix", ["; echo done", ">/tmp/output"], ids=["attached-semicolon", "redirect"])
async def test_mixed_trusted_and_unverified_shell_handlers_preserve_confirmed_ledger_issue(
    repo, codex_home, suffix,
):
    group, handler = _manifest(codex_home)
    _save_trust(codex_home, group, handler)
    other = {"type": "command", "command": f"python3 {codex_home}/hooks/{copies.OBSERVER_DIRNAME}/b.py"}
    group["hooks"].append(other)
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    detector = trust.CodexTrustDetector()
    [strong] = await detector.detect(_context(repo))
    assert strong.variant == ""
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    other["command"] += suffix
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None  # the trusted first handler cannot hide the unknown second one
    await ledger.apply_runs(repo, [run], utc_now(), host="cc")
    persisted = await repo.get_notice(strong.key)
    assert persisted.status == "active" and persisted.variant == ""


@pytest.mark.parametrize("damage", ["config_missing", "config_bad", "manifest_missing", "manifest_bad"], ids=str)
async def test_unreadable_trust_files_produce_no_data(repo, codex_home, damage):
    _manifest(codex_home)
    path = codex_home / ("config.toml" if damage.startswith("config") else "hooks.json")
    if damage.endswith("missing"):
        path.unlink()
    else:
        path.write_text("not a document")
    [run] = await run_detectors(_context(repo), [trust.CodexTrustDetector()])
    assert run.findings is None


async def test_unverified_uses_recent_persisted_codex_events_without_declaring_health(repo, codex_home):
    _manifest(codex_home, futureField=True)
    detector = trust.CodexTrustDetector()
    [weak] = await detector.detect(_context(repo))
    assert weak.variant == "unverified"
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    team = await repo.create_team("native", mode="coordinate")
    agent = await repo.create_agent(team_id=team.id, name="Codex", role="leader", session_id="test")
    await repo.update_agent(agent.id, harness="codex")
    # Production tool completion events have no data.harness: the persisted
    # session's agent identifies the host (hook_translator.py completion_data).
    event = await repo.create_event("cc.tool_complete", "session:test", {
        "session_id": "test", "tool_name": "exec_command", "tool_call_id": "call1",
    })
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None
    await ledger.apply_runs(repo, [run], utc_now(), host="cc")
    assert (await repo.get_notice(weak.key)).status == "active"
    async with get_session(repo._db_url) as session:
        await session.execute(update(EventModel).where(EventModel.id == event.id).values(
            timestamp=utc_now() - timedelta(days=8)))
    assert await detector.detect(_context(repo)) == [weak]


async def test_unverified_counts_a_recent_codex_tool_call_in_the_activity_table(repo, codex_home):
    # Tool calls are no longer stored as events: the activity row is the evidence.
    _manifest(codex_home, futureField=True)
    detector = trust.CodexTrustDetector()
    [weak] = await detector.detect(_context(repo))
    team = await repo.create_team("native-activity", mode="coordinate")
    agent = await repo.create_agent(team_id=team.id, name="Codex", role="leader", session_id="act")
    await repo.update_agent(agent.id, harness="codex")
    activity = await repo.record_codex_tool_activity(
        agent_id=agent.id, session_id="act", tool_call_id="call1", tool_name="exec_command", completed=True)
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None
    async with get_session(repo._db_url) as session:
        await session.execute(update(AgentActivityModel).where(AgentActivityModel.id == activity.id).values(
            timestamp=utc_now() - timedelta(days=8)))
    assert await detector.detect(_context(repo)) == [weak]
    # Another host's calls are no evidence about Codex's hooks.
    other = await repo.create_agent(team_id=team.id, name="Claude", role="member", session_id="cc")
    await repo.create_activity(agent_id=other.id, session_id="cc", tool_name="Bash")
    assert await detector.detect(_context(repo)) == [weak]


async def test_unverified_cannot_replace_confirmed_issue_even_after_manifest_changes(repo, codex_home):
    group, handler = _manifest(codex_home)
    detector = trust.CodexTrustDetector()
    [strong] = await detector.detect(_context(repo))
    await ledger.apply_runs(repo, await run_detectors(_context(repo), [detector]), utc_now(), host="cc")
    handler["futureField"] = True
    write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
    [run] = await run_detectors(_context(repo), [detector])
    assert run.findings is None
    await ledger.apply_runs(repo, [run], utc_now(), host="cc")
    persisted = await repo.get_notice(strong.key)
    assert persisted.status == "active" and persisted.variant == ""


def test_registry_host_and_timing_scope(repo):
    registry = [copies.CodexCopiesDetector(), trust.CodexTrustDetector()]
    ctx = _context(repo)
    # E16 is demand-only: no session start of either host runs it; a listing (fresh=1) from either does.
    for host in ("cc", "codex"):
        host_ctx = replace(ctx, host=host)
        assert [d.name for d in selected(host_ctx, "session_start", fresh=False, registry=registry)] == [
            "codex_copies"]
        assert selected(host_ctx, "prompt", fresh=False, registry=registry) == []
        assert len(selected(host_ctx, None, fresh=True, registry=registry)) == 2
    assert {d.name for d in detectors.REGISTRY} >= {"codex_copies", "codex_trust"}


@asynccontextmanager
async def _client(db_url, monkeypatch, registry):
    repository = StorageRepository(db_url=db_url)
    await repository.init_db()
    monkeypatch.setattr(deps, "_repository", repository)
    monkeypatch.setattr(deps, "_event_bus", EventBus(repo=repository))
    monkeypatch.setattr(detectors, "REGISTRY", tuple(registry))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        yield client, repository


@pytest.mark.parametrize("case", ["old", "modified", "missing"], ids=str)
async def test_api_persists_findings_preserves_missing_evidence_and_clears_only_verified_recovery(
    codex_home, tmp_path, monkeypatch, case,
):
    source, installed = _install(codex_home, tmp_path / "adapter")
    _manifest(codex_home)
    if case == "old":  # the source moved on: the version CURRENT names is behind
        (source / "hook.py").write_bytes(b"upgrade\n")
    elif case == "modified":  # the entry stub, by the receipt's rule
        (installed / "hook.py").write_bytes(b"user edit\n")
    elif case == "missing":
        (installed / "hook.py").unlink()
    detector = copies.CodexCopiesDetector()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'roundtrip.db'}"
    # E13 is Codex's own: its sessions get the line.
    body = {"host": "codex", "event": "SessionStart", "source": "startup",
            "session_id": "s1", "facts": {"fallback_language": "en", "entrypoint": "cli"}}
    try:
        async with _client(db_url, monkeypatch, [detector]) as (client, first):
            response = await client.post("/api/notices/pending", json=body)
            assert response.status_code == 200
            assert response.json()["user_text"] and len(response.json()["delivery_ids"]) == 1
            items = (await client.get("/api/notices?status=active")).json()["items"]
            assert len(items) == 1
            key = items[0]["key"]
        await close_db()
        broken = installed / copies.RECEIPT_NAME
        saved = broken.read_bytes()
        broken.unlink()
        async with _client(db_url, monkeypatch, [detector]) as (client, second):
            assert second is not first
            response = await client.post("/api/notices/pending", json={**body, "session_id": "s2"})
            assert response.status_code == 200
            detail = (await client.get(f"/api/notices/{key}")).json()
            expected_variant = case if case in {"modified", "missing"} else ""
            assert detail["notice"]["status"] == "active"
            assert detail["notice"]["variant"] == expected_variant
            assert len(detail["deliveries"]) == 2
            broken.write_bytes(saved)
            if case == "old":
                _switch(codex_home, tmp_path / "adapter")
            else:
                (installed / "hook.py").write_bytes(STUB)
            # A third HTTP request must clear through the real detector + catalog + ledger.
            await client.post("/api/notices/pending", json={**body, "session_id": "s3"})
        await close_db()
        async with _client(db_url, monkeypatch, [detector]) as (client, _):
            detail = (await client.get(f"/api/notices/{key}")).json()
            assert detail["notice"]["status"] == "cleared"
            assert len(detail["deliveries"]) == 2
    finally:
        await close_db()


@pytest.mark.parametrize("case", ["untrusted", "unverified"], ids=str)
async def test_codex_trust_is_listed_on_demand_and_never_pushed(codex_home, tmp_path, monkeypatch, case):
    """E16: no session start of either host shows it; a listing (fresh=1) finds, keeps and clears it."""
    group, handler = _manifest(codex_home, **({"futureField": True} if case == "unverified" else {}))
    detector = trust.CodexTrustDetector()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'roundtrip.db'}"
    starts = [{"host": host, "event": "SessionStart", "source": "startup", "session_id": f"{host}-1",
               "facts": {"fallback_language": "en", "entrypoint": "cli"}} for host in ("cc", "codex")]
    try:
        async with _client(db_url, monkeypatch, [detector]) as (client, first):
            for body in starts:
                response = await client.post("/api/notices/pending", json=body)
                assert response.status_code == 200 and response.json()["user_text"] == ""
            assert (await client.get("/api/notices?status=active")).json()["items"] == []  # starts do not detect
            items = (await client.get("/api/notices?status=active&fresh=1")).json()["items"]
            assert [item["catalog_id"] for item in items] == ["codex_untrusted"]
            key = items[0]["key"]
            assert items[0]["variant"] == ("unverified" if case == "unverified" else "")
            for body in starts:
                response = await client.post("/api/notices/pending", json={**body, "session_id": body["host"] + "-2"})
                assert response.json()["user_text"] == "" and response.json()["delivery_ids"] == []
        await close_db()
        broken = codex_home / "config.toml"
        saved = broken.read_bytes()
        broken.unlink()
        async with _client(db_url, monkeypatch, [detector]) as (client, second):
            assert second is not first
            await client.get("/api/notices?status=active&fresh=1")
            detail = (await client.get(f"/api/notices/{key}")).json()
            assert detail["notice"]["status"] == "active"  # no data clears nothing
            assert detail["deliveries"] == []
            # Read in a listing, never shown by a hook: the note does not claim the user just saw it.
            model_note = detail["rendered"]["en"]["model_note"]
            assert "/hooks" in model_note and "just showed" not in model_note and "tried to show" not in model_note
            broken.write_bytes(saved)
            handler.pop("futureField", None)
            write_json(codex_home / "hooks.json", {"hooks": {"SessionStart": [group]}})
            _save_trust(codex_home, group, handler)
            await client.get("/api/notices?status=active&fresh=1")
        await close_db()
        async with _client(db_url, monkeypatch, [detector]) as (client, _):
            detail = (await client.get(f"/api/notices/{key}")).json()
            assert detail["notice"]["status"] == "cleared" and detail["deliveries"] == []
    finally:
        await close_db()
