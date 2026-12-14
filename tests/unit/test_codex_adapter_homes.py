"""The ordinary Codex adapter CLI refreshes known homes through its installed entry points."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from testlib import home_env

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "scripts/codex_adapter.py"
OBSERVER = Path("hooks/ai-team-os-observer")


_WITH_WINDOWS = """
import json
import os
import runpy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

homes = json.loads(sys.argv.pop(1))
# The temporary HOME represents the test login account, never the real user's windows.
if sys.argv.pop(1) == "login" and os.name == "posix":
    import pwd
    pwd.getpwuid = lambda _: SimpleNamespace(pw_dir=os.environ["HOME"])
probe = ModuleType("aiteam.api.codex_windows")
probe.discover = lambda *, refresh=False: SimpleNamespace(
    targets={"thread": tuple(SimpleNamespace(codex_home=Path(home)) for home in homes)},
    complete=True, diagnostics=(),
)
sys.modules[probe.__name__] = probe
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def _cli(source, env, *args, live=(), login=True):
    return subprocess.run(
        [sys.executable, "-c", _WITH_WINDOWS, json.dumps(list(map(str, live))),
         "login" if login else "isolated",
         str(ADAPTER), args[0], "--repo-root", str(source), *map(str, args[1:])],
        env=env, capture_output=True, text=True,
    )


def _ok(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _current(home):
    return (home / OBSERVER / "CURRENT").read_text().strip()


@pytest.fixture
def installation(tmp_path):
    user = tmp_path / "user"
    user.mkdir()
    env = {**os.environ, **home_env(user), "CODEX_HOME": "", "AITEAM_DATA_DIR": str(tmp_path / "data")}
    env.pop("ORCA_USER_DATA_PATH", None)
    source = tmp_path / "source"
    shutil.copytree(ROOT / "plugin/harness/codex", source / "plugin/harness/codex")
    return user, source, env


def _new_release(source):
    script = source / "plugin/harness/codex/hooks/channel_unread_codex.py"
    script.write_bytes(script.read_bytes() + b"\n# New test release.\n")
    return script


def test_current_default_and_explicitly_installed_custom_home_refresh_together(tmp_path, installation):
    # Given a default installation and a custom installation made by targeting it explicitly.
    user, source, env = installation
    default = user / ".codex"
    custom = tmp_path / "custom profile"
    _ok(_cli(source, env, "install", "--hooks-only"))
    _ok(_cli(source, env, "install", "--hooks-only", "--codex-home", custom))
    before = _current(custom)
    assert _current(default) == before
    scripts = {home: (home / "hooks.json").read_bytes() for home in (default, custom)}
    script = _new_release(source)

    # When the operator previews and then applies an ordinary update from the default home.
    preview = _ok(_cli(source, env, "update", "--dry-run", "--no-migrate-data"))
    paths = [home / OBSERVER / "CURRENT" for home in (default, custom)]
    assert all(str(path) in preview for path in paths)
    assert all(path.read_text().strip() == before for path in paths)
    _ok(_cli(source, env, "update", "--no-migrate-data"))

    # Then both homes run the fresh version, with their registration bytes stable.
    for home in (default, custom):
        assert _current(home) != before
        assert (home / OBSERVER / "versions" / _current(home) / script.name).read_bytes() == script.read_bytes()
        assert (home / "hooks.json").read_bytes() == scripts[home]

    # Explicit and JSON updates keep the single-home contract even with both homes discoverable.
    previous = _current(default)
    _new_release(source)
    preview = json.loads(_ok(_cli(source, env, "update", "--json", "--dry-run", live=(custom,))))
    assert preview["targets"] and all(Path(target["path"]).is_relative_to(default) for target in preview["targets"])
    _ok(_cli(source, env, "update", "--codex-home", custom, "--no-migrate-data", live=(default,)))
    assert _current(default) == previous != _current(custom)


@pytest.mark.skipif(os.name == "nt", reason="Orca managed hook symlinks on the local POSIX host")
def test_orca_launch_home_installs_only_at_source_and_updates_the_shared_scripts(installation):
    # Given a current Orca account, another retained account and an older shared runtime.
    user, source, env = installation
    default = user / ".codex"
    orca = user / "Library/Application Support/orca"
    accounts = [orca / "codex-accounts" / account / "home" for account in ("account-1", "account-2")]
    accounts.append(orca / "codex-runtime-home/home")
    saved = {}
    (default / "hooks").mkdir(parents=True)
    for home in accounts:
        home.mkdir(parents=True)
        if home.parent.name != "codex-runtime-home":
            (home / ".orca-managed-home").write_text(home.parent.name + "\n")
        (home / "hooks").symlink_to(default / "hooks", target_is_directory=True)
        for name, content in {"hooks.json": b'{"hooks": {}}', "config.toml": b'model = "account"\n',
                              "auth.json": b'{"fixture": "isolated"}'}.items():
            path = home / name
            path.write_bytes(content)
            saved[path] = content
    env = {**env, "CODEX_HOME": str(accounts[0])}

    # When the operator runs install in the current account, registration goes to Orca's source.
    installed = _ok(_cli(source, env, "install", "--hooks-only"))
    assert "下次从 Orca 新启动" in installed
    assert all(str(account) in installed for account in accounts)
    assert not any(path.read_bytes() != content for path, content in saved.items())
    before = _current(default)
    # Represent the declarations present after Orca's normal refresh on account-1 only.
    manifest = accounts[0] / "hooks.json"
    saved[manifest] = (default / "hooks.json").read_bytes()
    manifest.write_bytes(saved[manifest])
    _new_release(source)

    # Then an explicit account target is local and protected. Ordinary update refreshes the source once.
    explicit = _cli(source, env, "update", "--codex-home", accounts[0], "--no-migrate-data")
    assert explicit.returncode != 0 and "由 Orca 管理" in explicit.stderr
    assert _current(default) == before
    updated = _ok(_cli(source, env, "update", "--no-migrate-data"))
    assert (str(accounts[0]) + "：已引用默认共享 Hook") in updated
    assert (str(accounts[1]) + "：下次从 Orca 新启动") in updated
    assert all(_current(home) == _current(default) != before for home in accounts)
    assert not any(path.read_bytes() != content for path, content in saved.items())


@pytest.mark.skipif(os.name == "nt", reason="Orca managed hook symlinks on the local POSIX host")
@pytest.mark.parametrize("view", ["status", "hint", "i28"])
@pytest.mark.parametrize("behind", [False, True], ids=["current", "behind"])
def test_orca_diagnostics_use_the_shared_installation(installation, view, behind):
    # Given an Orca account with linked scripts and roles, but its own regular manifest.
    user, older, env = installation
    default = user / ".codex"
    if behind:
        _new_release(older)
    _ok(_cli(older if behind else ROOT, env, "install", "--hooks-only", "--codex-home", default))
    current_version = _current(default)
    account = user / "Library/Application Support/orca/codex-accounts/account-1/home"
    account.mkdir(parents=True)
    (account / ".orca-managed-home").write_text("account-1\n")
    for name in ("hooks", "agents"):
        (account / name).symlink_to(default / name, target_is_directory=True)
    manifest = account / "hooks.json"
    account_hooks = b'{"hooks": {}}\n'
    manifest.write_bytes(account_hooks)
    env["CODEX_HOME"] = str(account)

    # When the operator checks the installed release from the account.
    if view == "status":
        status = _ok(_cli(ROOT, env, "status", "--hooks-only"))
        assert str(default / OBSERVER) in status
        assert f"Hook 链: {current_version}" in status and "在你的链接处" not in status
        expected_version = next(line.split("本仓库 ", 1)[1] for line in status.splitlines() if "Hook 链:" in line)
        assert (current_version != expected_version) is behind
        assert "注册: 已登记" in status
    elif view == "hint":
        command = ("import runpy; from pathlib import Path; "
                   "runpy.run_path('scripts/update.py')['_codex_hint'](Path.cwd())")
        hint = _ok(subprocess.run([sys.executable, "-B", "-c", command], cwd=ROOT, env=env,
                                  capture_output=True, text=True, timeout=30))
        assert ("Codex adapter is behind" in hint) is behind
        assert "linked layout" not in hint
        if behind:
            assert current_version in hint
    else:
        result = subprocess.run([sys.executable, str(ROOT / "scripts/check_codex_installed_hooks.py")],
                                env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == int(behind), result.stdout + result.stderr
        assert str(default / OBSERVER) in result.stdout
        assert f"当前版本 {current_version}；仓库版本" in result.stdout

    # Then the read-only diagnostics leave the account and shared version pointer intact.
    assert manifest.read_bytes() == account_hooks and _current(default) == current_version


@pytest.mark.skipif(os.name == "nt", reason="Codex on-demand runtime requires POSIX")
@pytest.mark.parametrize("via_parent", [False, True], ids=["direct-home", "explicit-file"])
def test_runtime_configure_does_not_write_an_orca_generated_config(installation, via_parent):
    # Given an Orca user's existing MCP mirror.
    user, _, env = installation
    home = user / "Library/Application Support/orca/codex-accounts/account-1/home"
    home.mkdir(parents=True)
    (home / ".orca-managed-home").write_text("account-1\n")
    config = home / "config.toml"
    url = "http://127.0.0.1:49201"
    before = f'[mcp_servers.ai-team-os]\nurl = "{url}/mcp/"\n'.encode()
    config.write_bytes(before)
    runtime = home / "owned-runtime"

    # When configure is aimed at that mirror, it refuses before touching the account or runtime.
    target = ["--codex-home", str(user), "--config-file", str(config)] if via_parent else ["--codex-home", str(home)]
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/codex_runtime.py"), "configure", "--api-url", url,
         "--runtime-dir", str(runtime), *target], env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0 and "由 Orca 管理" in result.stderr
    assert config.read_bytes() == before and not runtime.exists() and not (home / "bin").exists()


def test_live_relocated_orca_account_is_managed_without_inherited_orca_environment(tmp_path, installation):
    user, source, env = installation
    account = tmp_path / "app data/codex-accounts/account-1/home"
    account.mkdir(parents=True)
    (account / ".orca-managed-home").write_text("account-1\n")
    config = account / "config.toml"
    config.write_bytes(b'model = "orca"\n')
    result = _ok(_cli(source, env, "install", "--hooks-only", live=(account,)))
    assert str(account) in result and _current(user / ".codex")
    assert config.read_bytes() == b'model = "orca"\n' and not (account / OBSERVER).exists()


def test_ordinary_install_covers_verified_live_custom_home_and_preserves_foreign_source(tmp_path, installation):
    # Given two live custom homes, one already installed from another checkout.
    user, source, env = installation
    default = user / ".codex"
    new, other = tmp_path / "new-home", tmp_path / "other-home"
    new.mkdir()
    source_other = tmp_path / "other-source"
    shutil.copytree(source, source_other)
    _ok(_cli(source_other, env, "install", "--hooks-only", "--codex-home", other))
    previous = _current(other)
    _new_release(source)

    # When running a fresh ordinary install, include the new verified home and keep the other install's owner.
    installed = _cli(source, env, "install", "--hooks-only", live=(new, other))
    _ok(installed)
    assert str(other) in installed.stderr
    assert _current(new) == _current(default) != previous
    assert _current(other) == previous

    # Then normal updates can find the custom home through its registration even after the process closes.
    newer = _new_release(source)
    waiting = tmp_path / "live-without-install"
    waiting.mkdir()
    updated = _cli(source, env, "update", "--no-migrate-data", live=(waiting,))
    _ok(updated)
    assert str(waiting) in updated.stderr and not (waiting / OBSERVER).exists()
    assert (new / OBSERVER / "versions" / _current(new) / newer.name).read_bytes() == newer.read_bytes()
    assert _current(other) == previous


@pytest.mark.skipif(os.name == "nt", reason="Codex on-demand runtime requires POSIX")
def test_live_custom_install_inherits_connection_and_prepares_default_for_orca(tmp_path, installation):
    # Given an independent custom home selected by the caller and an existing Orca account.
    user, source, env = installation
    default = user / ".codex"
    selected = tmp_path / "selected"
    live = tmp_path / "open profile"
    account = user / "Library/Application Support/orca/codex-accounts/account-1/home"
    account.mkdir(parents=True)
    (account / ".orca-managed-home").write_text("account-1\n")
    (account / "config.toml").write_bytes(b'model = "orca"\n')
    live.mkdir()
    (live / "config.toml").write_bytes(b'model = "custom"\n')
    for relative in ("scripts/codex_runtime.py", "src/aiteam/mcp/http_headers.py"):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, path)
    env = {**env, "CODEX_HOME": str(selected)}
    url = "http://127.0.0.1:49302"

    # On a dry run all three independent file destinations are visible before the real install.
    plan = _ok(_cli(source, env, "install", "--api-url", url, "--dry-run", live=(live,)))
    assert all(str(home / OBSERVER / "CURRENT") in plan for home in (selected, default, live))
    assert all(not (home / OBSERVER).exists() for home in (selected, default, live))
    _ok(_cli(source, env, "install", "--api-url", url, live=(live,)))

    for home in (selected, default, live):
        parsed = tomllib.loads((home / "config.toml").read_text())
        server = parsed["mcp_servers"]["ai-team-os"]
        assert server["url"] == url + "/mcp/"
        assert str(home / "ai-team-os/runtime") in server["http_headers_helper"]
    assert tomllib.loads((live / "config.toml").read_text())["model"] == "custom"
    assert (account / "config.toml").read_bytes() == b'model = "orca"\n'
    assert not (account / "hooks.json").exists()
    opened_later = tmp_path / "newly-open-home"
    opened_later.mkdir()
    env.pop("AITEAM_API_URL", None)
    _ok(_cli(source, env, "install", live=(opened_later,)))
    config = tomllib.loads((opened_later / "config.toml").read_text())
    assert config["mcp_servers"]["ai-team-os"]["url"] == url + "/mcp/"


@pytest.mark.skipif(os.name == "nt", reason="login home isolation uses the POSIX account record")
def test_redirected_home_does_not_install_into_unrelated_live_homes(tmp_path, installation):
    user, source, env = installation
    outside = tmp_path / "outside-home"
    outside.mkdir()
    _ok(_cli(source, env, "install", "--hooks-only", live=(outside,), login=False))
    assert _current(user / ".codex")
    assert not (outside / OBSERVER).exists()


@pytest.mark.skipif(os.name == "nt", reason="uses a shared Hook directory symlink")
def test_shared_custom_hooks_are_updated_at_their_owning_home(tmp_path, installation):
    user, source, env = installation
    default = user / ".codex"
    custom = tmp_path / "shared-custom"
    _ok(_cli(source, env, "install", "--hooks-only"))
    before = _current(default)
    registration = (default / "hooks.json").read_bytes()
    custom.mkdir()
    (custom / "hooks").symlink_to(default / "hooks", target_is_directory=True)
    (custom / "hooks.json").write_bytes(registration)
    _new_release(source)
    stdout = _ok(_cli(source, env, "update", "--no-migrate-data", live=(custom,)))
    assert str(custom) in stdout and "共用" in stdout
    assert stdout.splitlines().count(f"write {default / OBSERVER / 'CURRENT'}") == 1
    assert _current(default) == _current(custom) != before
    assert (custom / "hooks.json").read_bytes() == registration
