import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.hooks import hook_core, hook_versions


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
