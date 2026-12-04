"""uninstall_main_chain.py: preview, confirm, remove the left-over global chain (E06, design §5.9).

Runs the script the way a user's session does: as a subprocess through the entry
stub of a chain the plugin's own self-heal installed (auto_install._sync_main_chain
from this tree's plugin/hooks) in a throwaway HOME: version folder, CURRENT, stubs,
owner record and registration as a plugin user has them (docs/atomic-install-design.md §3.6).
"""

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
from testlib import home_env, use_home

from aiteam.hooks import hook_versions  # the same bytes as plugin/hooks/hook_versions.py (I1)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "plugin" / "hooks" / "uninstall_main_chain.py"
USERS_HOOK = "/usr/local/bin/my-own-hook"
USERS_FILE = b"# someone else's hook\n"
USERS_SETTINGS = {"model": "opus", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": USERS_HOOK}]}]}}


def _chain(home: Path) -> Path:
    return home / ".claude" / "hooks" / "ai-team-os"


def _users_chain_hook(home: Path) -> str:
    """The user's own hook, kept in the chain folder and registered there: never taken for the OS's."""
    return f'"/usr/bin/python3" "{_chain(home)}/mail_reminder.py"'


def _users_settings(home: Path) -> dict:
    settings = json.loads(json.dumps(USERS_SETTINGS))
    settings["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": _users_chain_hook(home)}]}]
    return settings


def _os_files(home: Path) -> set[str]:
    """Every file the plugin wrote into the chain folder (relative): the running version by its manifest,
    a stub per entry, CURRENT and the owner record."""
    status = hook_versions.current(home / ".claude", _chain(home))
    folder = f"versions/{status.name}"
    return {".chain-owner.json", "CURRENT", *status.manifest.entries, f"{folder}/.manifest.json",
            *(f"{folder}/{name}" for name in status.manifest.files)}


def _commands(settings: dict) -> set[str]:
    return {hook["command"] for groups in settings.get("hooks", {}).values() for group in groups
            for hook in group["hooks"]}


def _os_commands(home: Path, settings: dict) -> set[str]:
    """The registrations the plugin's self-heal added: everything but the user's own."""
    return _commands(settings) - _commands(_users_settings(home))


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".aiteam").mkdir()
    (home / ".claude" / "settings.json").write_text(json.dumps(_users_settings(home), indent=2), encoding="utf-8")
    use_home(monkeypatch, home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(REPO_ROOT / "plugin"))
    spec = importlib.util.spec_from_file_location("auto_install_for_removal", SCRIPT.with_name("auto_install.py"))
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    assert installer._sync_main_chain(installer._hook_core(installer._user_notice())) > 0
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")  # the plugin is gone; its chain is left over
    assert hook_versions.current(home / ".claude", _chain(home)).whole
    (_chain(home) / "mail_reminder.py").write_bytes(USERS_FILE)
    return home


def _own(home: Path, installed_by: str | None) -> None:
    """The owner record auto_install / install.py leave next to the copies (None: no record)."""
    if installed_by is None:
        (_chain(home) / ".chain-owner.json").unlink(missing_ok=True)
    else:
        hook_versions.write_owner(home / ".claude", _chain(home),
                                  {"installed_by": installed_by, "baseline": "/x", "version": "1"})


DEAD_API = "http://127.0.0.1:9"  # nothing listens: never the real service on 8000


def local_records(home: Path) -> list[dict]:
    """The CC local record file, one JSON object per line ([] when there is none)."""
    path = home / ".aiteam" / "notice-local.cc.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def run(home: Path, *args: str, api_url: str = DEAD_API) -> tuple[int, dict]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CLAUDE_", "AITEAM_"))}
    env.update(home_env(home))
    env["AITEAM_API_URL"] = api_url
    script = _chain(home) / "uninstall_main_chain.py"  # the entry stub, as E06 tells the model to run it
    result = subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True,
                            encoding="utf-8", env=env, cwd=str(home), timeout=30)
    assert result.stdout.strip(), f"exit {result.returncode}, no JSON document:\n{result.stderr}"
    return result.returncode, json.loads(result.stdout)


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def test_missing_data_directory_is_refused_before_anything_is_deleted(home):
    """Without the data directory it is unknown whether a source install owns the chain."""
    (home / ".aiteam").rmdir()
    before = _md5(home / ".claude" / "settings.json")
    code, shown = run(home)
    assert code != 0 or shown.get("refusal"), shown
    assert "cannot be found" in (shown.get("refusal") or shown.get("error") or "")
    assert _md5(home / ".claude" / "settings.json") == before
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir()
    assert not (home / ".aiteam").exists() and not (home / ".claude" / "data").exists()


def test_preview_lists_entries_files_and_unrecognized_ones(home):
    before = _md5(home / ".claude" / "settings.json")
    code, shown = run(home)
    assert code == 0 and shown["mode"] == "preview" and shown["plugin"] == "removed"
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert {entry["command"] for entry in shown["entries"]} == _os_commands(home, settings)
    assert len(shown["entries"]) == len(_os_commands(home, settings)) > 0
    assert {item["name"] for item in shown["files"] if not item["unrecognized"]} == _os_files(home)
    assert [item["name"] for item in shown["files"] if item["unrecognized"]] == ["mail_reminder.py"]
    assert "mail_reminder.py" in shown["warnings"][0]
    assert shown["confirm_token"] and _md5(home / ".claude" / "settings.json") == before


def test_apply_removes_only_the_chain_backs_up_and_records_consent(home):
    original = (home / ".claude" / "settings.json").read_text(encoding="utf-8")
    entries, files = len(_os_commands(home, json.loads(original))), len(_os_files(home))
    _code, shown = run(home)
    code, done = run(home, "--apply", shown["confirm_token"], "--user-quote", "清理 OS 残留，确认")
    assert code == 0 and done["success"] and done["consent_recorded"] == "local"
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings == _users_settings(home), "only the OS's registrations go"
    assert Path(done["backup"]).read_text(encoding="utf-8") == original
    # Every file the OS wrote is gone; the user's own file stays byte for byte, and the folder with it.
    chain = _chain(home)
    assert sorted(path.name for path in chain.iterdir()) == ["mail_reminder.py"]
    assert (chain / "mail_reminder.py").read_bytes() == USERS_FILE and done["folder_removed"] == ""
    records = local_records(home)
    consent = next(record for record in records if record["kind"] == "consent")
    assert consent["change"] == "remove_main_chain" and consent["user_quote"] == "清理 OS 残留，确认"
    assert consent["entries_removed"] == entries and consent["files_removed"] == files
    assert any(record["kind"] == "local_clear" and record["key"] == "orphan_main_chain" for record in records)


def test_apply_without_the_users_words_or_after_a_change_is_refused(home):
    settings = home / ".claude" / "settings.json"
    _code, shown = run(home)
    code, refused = run(home, "--apply", shown["confirm_token"])
    assert code == 1 and "--user-quote" in refused["error"]
    (home / ".claude" / "hooks" / "ai-team-os" / "new_hook.py").write_text("x\n", encoding="utf-8")
    code, refused = run(home, "--apply", shown["confirm_token"], "--user-quote", "yes")
    assert code == 1 and "changed since the preview" in refused["error"]
    code, refused = run(home, "--apply", "nonsense", "--user-quote", "yes")
    assert code == 1 and "malformed" in refused["error"]
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir() and "ai-team-os" in settings.read_text(encoding="utf-8")


def test_expired_token_is_refused(home, monkeypatch):
    use_home(monkeypatch, home)
    monkeypatch.setenv("AITEAM_API_URL", DEAD_API)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    spec = importlib.util.spec_from_file_location("uninstall_chain_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    token = module.preview(now=1000)["confirm_token"]
    assert "expired" in module.apply(token, "yes", now=1000 + 601)["error"]
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir()


def test_active_plugin_or_source_install_is_refused(home):
    plugins = home / ".claude" / "plugins" / "installed_plugins.json"
    plugins.parent.mkdir(parents=True)
    plugins.write_text(json.dumps({"plugins": {"ai-team-os@m": [{"version": "1.14.0"}]}}), encoding="utf-8")
    _code, shown = run(home)
    assert shown["plugin"] == "active" and shown["confirm_token"] == "" and "enabled" in shown["refusal"]
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    settings["enabledPlugins"] = {"ai-team-os@m": False}
    (home / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    _code, shown = run(home)
    assert shown["plugin"] == "disabled" and shown["confirm_token"]
    _own(home, "source")
    _code, shown = run(home)
    assert shown["confirm_token"] == "" and "source install" in shown["refusal"]


# Who owns the chain is the record next to the copies, per config folder
# (docs/config-dir-compat-design.md §4.3), not the machine-wide install_path.txt.

def test_a_source_owned_chain_is_refused_without_a_machine_wide_marker(home):
    """owner=source: refused, even though no install_path.txt exists on this machine."""
    _own(home, "source")
    assert not (home / ".aiteam" / "install_path.txt").exists()
    before = _md5(home / ".claude" / "settings.json")
    _code, shown = run(home)
    assert shown["confirm_token"] == "" and "source install" in shown["refusal"]
    code, applied = run(home, "--apply", "1.x", "--user-quote", "remove it")
    assert code == 1 and "source install" in applied["error"]
    assert _md5(home / ".claude" / "settings.json") == before
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir()


def test_a_plugin_owned_chain_is_removable_while_another_folder_has_a_source_install(home):
    """owner=plugin: the machine's source install elsewhere (install_path.txt) does not own this folder."""
    (home / ".aiteam" / "install_path.txt").write_text("/src", encoding="utf-8")
    (_chain(home) / "mail_reminder.py").unlink()  # nothing of the user's: the folder goes too
    _code, shown = run(home)
    assert shown["refusal"] == "" and shown["confirm_token"]
    code, applied = run(home, "--apply", shown["confirm_token"], "--user-quote", "remove it")
    assert code == 0 and applied["folder_removed"], applied
    assert not (home / ".claude" / "hooks" / "ai-team-os").exists()


@pytest.mark.parametrize(("legacy", "removable"), [
    ("none", False),                # nothing says who installed it: unknown is not "plugin"
    ("install_path", False),        # the older rule: a source install
    ("main_chain_plugin", True),    # the older rule: main-chain.json says plugin
])
def test_a_chain_without_an_owner_record_follows_the_older_rule(home, legacy, removable):
    _own(home, None)
    if legacy == "install_path":
        (home / ".aiteam" / "install_path.txt").write_text("/src", encoding="utf-8")
    elif legacy == "main_chain_plugin":
        (home / ".aiteam" / "main-chain.json").write_text('{"installed_by": "plugin"}', encoding="utf-8")
    _code, shown = run(home)
    assert bool(shown["confirm_token"]) is removable, shown
    if not removable:
        assert shown["refusal"]


async def test_consent_record_imports_as_one_event(home, tmp_path):
    from aiteam.services.notices import ledger
    from aiteam.storage.connection import close_db
    from aiteam.storage.repository import StorageRepository

    _code, shown = run(home)
    run(home, "--apply", shown["confirm_token"], "--user-quote", "ok")
    records = local_records(home)
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'u.db'}")
    await repo.init_db()
    try:
        await ledger.import_local_records(repo, "cc", records, ledger.utc_now())
        await ledger.import_local_records(repo, "cc", records, ledger.utc_now())
        [event] = await repo.list_events(event_type="decision.user_config_write")
        assert event.data["change"] == "remove_main_chain" and event.data["host"] == "cc"
    finally:
        await close_db()


def test_unparseable_settings_is_refused_before_anything_is_deleted(home):
    settings = home / ".claude" / "settings.json"
    settings.write_text(settings.read_text(encoding="utf-8")[:-3], encoding="utf-8")
    _code, shown = run(home)
    assert shown["confirm_token"] == "" and "JSON" in shown["refusal"]
    code, refused = run(home, "--apply", "1.abc", "--user-quote", "yes")
    assert code == 1 and "JSON" in refused["error"]
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir()


def test_symlinked_folder_is_refused(home, tmp_path):
    chain = home / ".claude" / "hooks" / "ai-team-os"
    real = tmp_path / "elsewhere"
    shutil.move(str(chain), str(real))
    chain.symlink_to(real, target_is_directory=True)
    _code, shown = run(home)
    assert shown["confirm_token"] == "" and "symbolic link" in shown["refusal"]
    assert (real / "send_event.py").exists()


@pytest.mark.skipif(os.name == "nt", reason="a read-only folder does not stop its files being deleted on Windows")
def test_folder_removal_failure_is_reported_and_recorded(home):
    chain = _chain(home)
    _code, shown = run(home)
    (version,) = (chain / "versions").iterdir()
    version.chmod(0o555)  # the version folder's files cannot be unlinked
    try:
        code, done = run(home, "--apply", shown["confirm_token"], "--user-quote", "清理")
    finally:
        version.chmod(0o755)
    assert code == 1 and done["success"] is False and done["status"] == "partial"
    assert done["settings_changed"] and Path(done["backup"]).exists() and done["error"]
    assert done["folder_removed"] == "" and done["consent_recorded"] == "local"
    records = local_records(home)
    consent = next(record for record in records if record["kind"] == "consent")
    assert consent["status"] == "partial"
    # A partial run does not claim the leftover is gone.
    assert not any(record["kind"] == "local_clear" for record in records)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_consent_and_clear_reach_a_running_api(home, tmp_path):
    """After removal no hook will ever import local records: the script must tell the API itself."""
    import sqlite3
    import time
    import urllib.request

    port = _free_port()
    db = tmp_path / "api.db"
    api_home = tmp_path / "api-home"
    (api_home / ".aiteam").mkdir(parents=True)  # the API never starts without a data directory
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE_", "AITEAM_"))}
    env.update(HOME=str(api_home), AITEAM_DB_PATH=str(db), PYTHONPATH=str(REPO_ROOT / "src"),
               XDG_CACHE_HOME=str(tmp_path / "cache"), NO_PROXY="*")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for _ in range(100):
            try:
                opener.open(f"{base}/api/health", timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        register = urllib.request.Request(
            f"{base}/api/notices", method="POST", headers={"Content-Type": "application/json"},
            data=json.dumps({"key": "orphan_main_chain", "catalog_id": "orphan_main_chain"}).encode())
        opener.open(register, timeout=5).read()
        _code, shown = run(home, api_url=base)
        code, done = run(home, "--apply", shown["confirm_token"], "--user-quote", "清理 OS 残留", api_url=base)
        assert code == 0 and done["consent_recorded"] == "api"
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
        events = connection.execute(
            "SELECT json_extract(data, '$.user_quote') FROM events WHERE type = 'decision.user_config_write'"
        ).fetchall()
        status = connection.execute("SELECT status FROM notices WHERE key = 'orphan_main_chain'").fetchone()
    assert events == [("清理 OS 残留",)] and status == ("cleared",)
    assert all(record["kind"] != "consent" for record in local_records(home))
