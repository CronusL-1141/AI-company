import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import install
from aiteam.hooks import hook_core, hook_versions
from aiteam.types import AdapterTarget


@pytest.fixture
def profile(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        folder = tmp_path / key
        folder.mkdir()
        monkeypatch.setenv(key, str(folder))
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "isolated.db"))
    return Path(os.environ["CLAUDE_CONFIG_DIR"])


def _register_release(root, chain, version, *, installed_by="package"):
    entry = b'''import json
import sys

import sibling

print(json.dumps(["ENTRY", sibling.VERSION, sys.argv, __file__, sys.path[0], sys.stdin.read()]))
print("hook diagnostic", file=sys.stderr)
raise SystemExit(7)
'''.replace(b"ENTRY", version.encode())
    files = {"test_entry.py": entry, "sibling.py": f"VERSION = {version!r}\n".encode()}
    release = hook_versions.Release(version, files, ("test_entry.py",))
    plan = hook_versions.plan(root, chain, release, installed_by=installed_by)
    hook_versions.apply(plan, owner={"installed_by": installed_by, "version": version})
    return release


def test_plugin_cannot_prepare_over_a_package_chain(profile):
    chain = hook_core.cc_main_chain_dir()
    release = _register_release(profile, chain, "package")
    assert hook_core.chain_owner()["installed_by"] == "package"
    assert hook_core.main_chain_owner()["installed_by"] == "package"
    snapshot = {p.relative_to(chain): p.read_bytes() for p in chain.rglob("*") if p.is_file()}

    plugin = hook_versions.Release("plugin", {"test_entry.py": b"pass\n"}, ("test_entry.py",))
    plan = hook_versions.plan(profile, chain, plugin, installed_by="plugin", owner="source")
    assert "package" in plan.refusal
    with pytest.raises(RuntimeError, match="package"):
        hook_versions.prepare(plan, owner={"installed_by": "plugin"})

    assert hook_versions.read_current(profile, chain) == (release.name, None)
    assert {p.relative_to(chain): p.read_bytes() for p in chain.rglob("*") if p.is_file()} == snapshot


def test_explicit_claude_config_uses_logical_path_for_global_registration(profile, monkeypatch):
    home = Path.home()
    assert hook_core.own_cc_config_dir() == profile
    assert hook_core.cc_global_config_for(profile) == hook_core.cc_global_config()

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    default = hook_core.own_cc_config_dir()
    global_file = hook_core.cc_global_config()
    assert global_file.parent == home
    assert hook_core.cc_global_config_for(default) == global_file
    assert hook_core.cc_global_config_for(profile) == profile / global_file.name

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default))
    assert hook_core.cc_global_config_for(default) == default / global_file.name
    assert hook_core.cc_global_config_for(default) == hook_core.cc_global_config()


def _run_hook(host, script, release, args=()):
    launcher = ("import sys; from pathlib import Path; from types import ModuleType; "
                "from aiteam.desktop.hooks import run_hook; "
                "sys.modules['sibling'] = ModuleType('sibling'); sys.modules['sibling'].VERSION = 'ambient'; "
                "raise SystemExit(run_hook(sys.argv[1], Path(sys.argv[2]), sys.argv[4:], sys.argv[3]))")
    return subprocess.run([sys.executable, "-B", "-c", launcher, host, str(script), release, *args],
                          input="from host\n", text=True, encoding="utf-8", capture_output=True, check=False,
                          timeout=15)


@pytest.mark.parametrize(("host", "chain_name"), [("cc", "ai-team-os"), ("codex", "ai-team-os-observer")])
def test_package_invocation_pins_entry_and_support_across_current_switch_and_rollback(profile, host, chain_name):
    root = profile if host == "cc" else Path(os.environ["CODEX_HOME"])
    chain = root / "hooks" / chain_name
    original = _register_release(root, chain, "original")
    newer = _register_release(root, chain, "newer")
    stub = chain / "test_entry.py"
    args = ["SessionStart", '甲 "乙"', "", " trailing\\"]

    assert hook_versions.read_current(root, chain) == (newer.name, None)
    result = _run_hook(host, stub, original.name, args)

    assert result.returncode == 7, result.stderr
    path = (chain / "versions" / original.name / stub.name).resolve()
    assert json.loads(result.stdout) == ["original", "original", [str(path), *args], str(path), str(path.parent),
                                         "from host\n"]
    assert result.stderr == "hook diagnostic\n"
    assert not list(path.parent.glob("__pycache__"))

    hook_versions.switch(root, chain, original.name)
    result = _run_hook(host, stub, newer.name, args)
    assert result.returncode == 7, result.stderr
    assert json.loads(result.stdout)[:2] == ["newer", "newer"]
    assert hook_versions.read_current(root, chain) == (original.name, None)


def test_package_does_not_fall_back_when_the_selected_release_is_missing(profile):
    from aiteam.desktop.hooks import run_hook
    from aiteam.desktop.layout import PackageError

    chain = hook_core.cc_main_chain_dir()
    _register_release(profile, chain, "current")

    with pytest.raises(PackageError) as error:
        run_hook("cc", chain / "test_entry.py", [], "missing")

    assert error.value.reason == "invalid_hook_release"


@pytest.mark.skipif(os.name != "posix", reason="POSIX Claude Code shell commands")
def test_package_rejects_relative_stub_outside_claude_config(profile, monkeypatch):
    from aiteam.desktop.hooks import hook_root
    from aiteam.desktop.layout import PackageError

    chain = hook_core.cc_main_chain_dir()
    _register_release(profile, chain, "current")
    monkeypatch.chdir(profile.parent)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "another-profile")

    with pytest.raises(PackageError) as error:
        hook_root("cc", (chain / "test_entry.py").relative_to(profile.parent))

    assert error.value.reason == "invalid_hook"


def test_package_leaves_a_retired_entry_as_a_noop(profile):
    from aiteam.desktop.hooks import run_hook

    chain = hook_core.cc_main_chain_dir()
    _register_release(profile, chain, "older")
    retired = hook_versions.Release("current", {}, ())
    hook_versions.apply(hook_versions.plan(profile, chain, retired, installed_by="package"))
    stub = chain / "test_entry.py"

    assert hook_versions.stub_at(profile, stub)
    assert run_hook("cc", stub, [], retired.name) == 0


# --------------------------------------------------------------------------- leaving Claude Code as it was

USERS = {"type": "command", "command": "echo mine", "timeout": 42}
MODERN, WITHOUT_HTTP_HOOKS = "", "2.0.0"  # Claude Code: a version that cannot be told, one too old


@pytest.fixture(scope="module")
def materials(tmp_path_factory):
    """What a build carries of the hooks: this release's, and v1.19.0's, a process each."""
    root = Path(install.__file__).parent
    builds = tmp_path_factory.mktemp("builds")
    for build, appended in (("this", ""), ("v1.19.0", "\ndel registrations\n")):
        for folder in ("plugin/hooks", "src/aiteam/hooks"):
            shutil.copytree(root / folder, builds / build / "materials" / folder,
                            ignore=shutil.ignore_patterns("__pycache__"))
        text = (root / "install.py").read_text(encoding="utf-8")
        (builds / build / "materials/install.py").write_text(text + appended, encoding="utf-8")
    return builds


@pytest.fixture
def change(profile, materials, monkeypatch):
    """Connect settings with a build, or update them from ``active``: (the settings, the receipt's hooks)."""
    from aiteam.desktop import claude_chain, claude_config

    def connect(settings, *, build="this", active=None, claude=MODERN):
        monkeypatch.setattr(claude_chain, "cc_version", lambda: claude)
        target = AdapterTarget(host="cc", root=profile, global_config=profile / ".claude.json",
                               program_root=profile.parent / "program", version_dir=materials / build,
                               api_url="http://127.0.0.1:1")
        patches, _ = claude_chain.registration(target, hook_core.cc_main_chain_dir(), settings, prior_source=True,
                                               active=None if active is None else {"hooks": active})
        receipt = patches if active is None else claude_chain.compose(active, patches)
        return claude_config.with_hooks(settings, patches), json.loads(json.dumps(receipt, sort_keys=True))

    return connect


def _leave(settings, receipt):
    from aiteam.desktop import claude_config

    return claude_config.with_hooks(settings, receipt, reverse=True)


def _source_settings():
    """What the source installer of v1.19.0 leaves in settings.json."""
    surface = [(event, matcher, [hook_versions.command_handler(install.hook_command(script, arg), timeout)
                                 for script, arg, timeout in entries])
               for event, matcher, entries in install.HOOK_SURFACE]
    return hook_versions.merge_registration({}, surface, install._is_our_hook)[0]


def _with_the_users(settings, what, where):
    """``settings`` with a hook of the user's own in every OS group, or in a group of its own in every event."""
    def add(rows, row):
        rows.insert({"before": 0, "between": len(rows) // 2, "after": len(rows)}[where], row)

    for groups in settings["hooks"].values():
        if what == "handler":
            for group in groups:
                add(group["hooks"], USERS)
        elif what == "group":
            add(groups, {"matcher": "Read", "hooks": [USERS]})
        elif what == "group like the next":
            next_one = groups[0 if where == "before" else len(groups) // 2 if where == "between" else -1]
            add(groups, {**next_one, "hooks": [USERS]})
    return settings


def _text(settings):
    return json.dumps(settings, indent=1)


@pytest.mark.parametrize("where", ["before", "between", "after"])
@pytest.mark.parametrize("what", ["nothing", "handler", "group", "group like the next"])
def test_leaving_puts_every_source_hook_back_where_it_was(change, what, where):
    original = _with_the_users(_source_settings(), what, where)
    connected, receipt = change(original)
    assert "deep_review_link.py" in _text(original) and '"http"' in _text(connected)
    assert _text(_leave(connected, receipt)) == _text(original)

    # Connected by v1.19.0's build, updated by this one, then repaired with a Claude Code that posts nothing.
    settings, receipt = change(original, build="v1.19.0")
    for item in receipt:
        del item["timeout_before"]  # v1.19.0 wrote none
    assert _text(_leave(settings, receipt)) == _text(original)
    for claude in (MODERN, WITHOUT_HTTP_HOOKS):
        settings, receipt = change(settings, active=receipt, claude=claude)
        assert _leave(settings, receipt) == original
    assert '"http"' not in _text(settings)


def _registered(settings):
    return sorted((event, group.get("matcher", ""), handler["command"])
                  for event, groups in settings["hooks"].items() for group in groups for handler in group["hooks"])


def _without_the_users(settings):
    kept = {event: [{**group, "hooks": rows} for group in groups
                    if (rows := [handler for handler in group["hooks"] if handler != USERS])]
            for event, groups in settings["hooks"].items()}
    return {"hooks": {event: groups for event, groups in kept.items() if groups}}


@pytest.mark.parametrize("meanwhile", ["the user added hooks", "the user removed hooks", "no places in the receipt"])
def test_leaving_works_where_the_places_no_longer_fit(change, meanwhile):
    connected, receipt = change(_with_the_users(_source_settings(), "handler", "before"))
    if meanwhile == "the user added hooks":
        for what in ("handler", "group", "group like the next"):
            _with_the_users(connected, what, "before")
    elif meanwhile == "the user removed hooks":
        connected = _without_the_users(connected)
    else:
        assert [item.pop("taken_from") for item in receipt if item["after"] is None]
    users = [row for row in _registered(connected) if row[2] == USERS["command"]]
    assert _registered(_leave(connected, receipt)) == sorted(_registered(_source_settings()) + users)
