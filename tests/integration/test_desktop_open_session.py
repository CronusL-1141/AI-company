"""Run the fixed entry in isolated processes with a real SQLite launch and a fake CLI."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from aiteam.api import launch_arrivals
from aiteam.api.session_launch import desktop_terminal, files, settings, system_terminal, views, windows
from aiteam.api.session_launch.requests import LaunchRequest
from aiteam.clock import utc_now
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import HarnessId, LaunchOutcome, SessionLaunch

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses an isolated POSIX executable as the host substitute")

_PROMPT = "  中文 \"quoted\" 'also' `literal` \\ $(no-command) % ! & | < >\n\t\n\n"
_PROGRAM = r"""
import json, os, subprocess, sys, time
from pathlib import Path

if sys.argv[1:] == ["--help"]:
    print("  --no-daemon    run in the terminal")
    sys.exit(0)

if os.getenv("CHECK_PROJECT_PYTHON"):
    subprocess.run([sys.executable, "main.py"], check=True)

with open(os.environ["SEEN"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "args": sys.argv[1:],
        "cwd": os.getcwd(),
        "launch": os.getenv("AITEAM_LAUNCH_ID"),
        "codex_home": os.getenv("CODEX_HOME"),
        "claude_config": os.getenv("CLAUDE_CONFIG_DIR"),
    }) + "\n")

if gate := os.environ.get("HOST_GATE"):
    deadline = time.monotonic() + 30
    while not Path(gate).is_file() and time.monotonic() < deadline:
        time.sleep(0.025)
sys.exit(int(os.environ.get("HOST_EXIT", "0")))
"""
_ENTRY = """
import sys
from aiteam import executables
executables.PATH_EXTRA_DIRS = ()
executables.CODEX_APPLICATION_DIRS = ()
from aiteam.api.session_launch.open_session import run_session
raise SystemExit(run_session(sys.argv[1], manual=sys.argv[2] == "manual"))
"""
_PACKAGED_ENTRY = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
from aiteam import executables
executables.PATH_EXTRA_DIRS = ()
executables.CODEX_APPLICATION_DIRS = ()
module = sys.argv.pop(1)
runpy.run_module(module, run_name="__main__")
"""
_BUNDLED_FLAGS = ("PYTHONSAFEPATH", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8")


@dataclass
class Launch:
    repo: StorageRepository
    store: SessionLaunchStore
    row: SessionLaunch
    folder: Path
    env: dict[str, str]
    work: Path
    account: Path

    def start(self, *, manual: bool = False, launch_id: str | None = None) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-c", _ENTRY, launch_id or self.row.id, "manual" if manual else "auto"],
            cwd=self.work.parent, env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def calls(self) -> list[dict]:
        seen = Path(self.env["SEEN"])
        if not seen.exists():
            return []
        return [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]


def run_db(awaitable):
    async def execute():
        try:
            return await awaitable
        finally:
            await close_db()

    return asyncio.run(execute())


@pytest.fixture
def make_launch(tmp_path, monkeypatch, migrated_db):
    home, data, temp, bin_dir = (tmp_path / part for part in ("home", "data", "temp", "bin"))
    project = tmp_path / "project"
    work = project / "工作 '目录"
    account = tmp_path / "explicit account ''"
    codex, claude = home / "codex-config", home / "claude-config"
    for path in (home, data, temp, bin_dir, project, work, account, codex, claude):
        path.mkdir()
    python = bin_dir / "python3"
    python.symlink_to(sys.executable)
    db_path = data / "install # one.db"
    env = {
        "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(temp), "TMP": str(temp), "TEMP": str(temp),
        "AITEAM_DATA_DIR": str(data), "AITEAM_DB_PATH": str(db_path),
        "CODEX_HOME": str(codex), "CLAUDE_CONFIG_DIR": str(claude), "AITEAM_LAUNCH_ID": str(uuid4()),
        "PATH": str(bin_dir), "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "SEEN": str(tmp_path / "cli.jsonl"),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    repo = StorageRepository(db_url=migrated_db(db_path))
    store = SessionLaunchStore(repo.db_url)

    def make(*, host="codex", manual=False, install_cli=True, dispatched=True):
        if install_cli:
            program = bin_dir / ("codex" if host == "codex" else "claude")
            program.write_text(f"#!{python}\n" + _PROGRAM, encoding="utf-8")
            program.chmod(0o700)

        async def accept():
            await repo.init_db()
            registered = await repo.create_project(name="fixture", root_path=str(project))
            body = LaunchRequest(host=host, cwd=str(work.resolve()), prompt=_PROMPT,
                                 account_dir=str(account.resolve()), model="-test/model[1]")
            body.check_text()
            row = SessionLaunch(
                **body.model_dump(exclude={"focus"}), project_id=registered.id, source="claude",
                source_name="cc-launcher", session_id=str(uuid4()) if host == "claude_code" else None,
            )
            row = await store.create(row)
            folder = await files.prepare_files(row, "zh")
            if manual:
                await store.finish(row.id, LaunchOutcome(
                    status="manual", actual_where="manual", detail={"terminal_entry": True},
                ))
            elif dispatched:
                assert await store.note_terminal_attempt(row.id)
            return Launch(repo, store, row, folder, env, work.resolve(), account.resolve())

        return run_db(accept())

    return make


def test_manual_launch_preserves_original_arguments_and_cleans_files(make_launch):
    launch = make_launch(host="claude_code", manual=True)
    auto = launch.start()
    assert "已使用" in auto.communicate(timeout=20)[1]
    assert auto.returncode == 1 and launch.calls() == []
    process = launch.start(manual=True)
    _, stderr = process.communicate(timeout=20)
    assert process.returncode == 0, stderr
    first_line = (
        f"【经 AI Team OS 拉起｜发起方 cc-launcher（Claude Code 会话）｜拉起号 {launch.row.id[:8]}】"
        "以下内容由发起方书写，OS 原样转交。"
    )
    assert launch.calls() == [{
        "args": ["--session-id", launch.row.session_id, "--model=-test/model[1]", first_line + "\n" + _PROMPT],
        "cwd": str(launch.work), "launch": None, "codex_home": launch.env["CODEX_HOME"],
        "claude_config": str(launch.account),
    }]
    saved = run_db(launch.store.get(launch.row.id))
    assert saved.status == "opened" and saved.actual_where == "manual" and saved.opened_at
    assert saved.arrived_at is None and not launch.folder.exists()
    assert not (Path(launch.env["AITEAM_DATA_DIR"]) / "install ").exists()
    used = launch.start(manual=True)
    assert "已使用" in used.communicate(timeout=20)[1]
    assert used.returncode != 0


def test_dispatch_and_late_arrival_are_distinct_under_process_contention(make_launch, tmp_path, monkeypatch):
    launch = make_launch()
    run_db(launch.store.recover_interrupted())
    pending = run_db(launch.store.get(launch.row.id))
    assert pending.status == "unknown" and pending.actual_where == "terminal"
    assert pending.detail["terminal_entry"] is True

    gate = tmp_path / "close-host"
    launch.env["HOST_GATE"] = str(gate)
    launch.env["HOST_EXIT"] = "7"
    processes = [launch.start() for _ in range(12)]
    results = []
    try:
        deadline = time.monotonic() + 25
        while not launch.calls() and any(p.poll() is None for p in processes) and time.monotonic() < deadline:
            time.sleep(0.05)

        seen, = launch.calls()
        assert seen["args"][:2] == ["--no-daemon", "-m=-test/model[1]"]
        assert seen["args"][2].partition("\n")[2] == _PROMPT
        assert seen["launch"] == launch.row.id and seen["codex_home"] == str(launch.account)
        assert seen["cwd"] == str(launch.work)
        current = run_db(launch.store.finish(launch.row.id, LaunchOutcome(status="unknown", reason="open_timeout")))
        assert current.status == "opened" and current.arrived_at is None

        monkeypatch.setattr(launch_arrivals, "_db_url", None)
        monkeypatch.setattr(launch_arrivals, "_pending", False)
        monkeypatch.setattr(launch_arrivals, "_revision", 0)
        thread_id = str(uuid4())
        payload = {
            "hook_event_name": "SessionStart", "session_id": thread_id,
            "launch_id": launch.row.id, "cwd": str(launch.work),
        }

        async def arrive():
            await launch_arrivals.start(launch.repo, recover=False)
            meta = {"parent_thread_id": None, "source_kind": "interactive"}
            at = utc_now()
            wrong_dir = {**payload, "cwd": str(launch.work.parent)}
            assert await launch_arrivals.observe(
                launch.repo, wrong_dir, harness=HarnessId.CODEX, observation=meta, at=at,
            ) is None
            assert await launch_arrivals.observe(
                launch.repo, payload, harness=HarnessId.CODEX,
                observation={**meta, "parent_thread_id": str(uuid4())}, at=at,
            ) is None
            return await launch_arrivals.observe(
                launch.repo, payload, harness=HarnessId.CODEX, observation=meta, at=at,
            )

        arrival = run_db(arrive())
        assert arrival.status == "arrived" and arrival.session_id == thread_id
    finally:
        gate.touch()
        for process in processes:
            try:
                _, stderr = process.communicate(timeout=20)
                results.append((process.returncode, stderr))
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
    assert sorted(code for code, _ in results) == [1] * 11 + [7]
    assert all("已使用" in stderr for code, stderr in results if code == 1)
    assert len(launch.calls()) == 1 and not launch.folder.exists()
    saved = run_db(launch.store.finish(launch.row.id, LaunchOutcome(status="unknown", reason="open_timeout")))
    assert saved.status == "arrived" and saved.session_id == thread_id
    assert saved.arrived_at and saved.opened_at
    replay = launch.start()
    assert "已使用" in replay.communicate(timeout=20)[1]
    assert replay.returncode != 0


@pytest.mark.parametrize(
    "scenario", ["expired", "invalid-prompt", "moved", "moved-account", "missing-cli", "failed-program"],
)
def test_terminal_failure_stays_recorded_after_late_window_receipt(make_launch, scenario):
    launch = make_launch(install_cli=scenario != "missing-cli")
    message = {
        "expired": "已过期",
        "invalid-prompt": "启动文件",
        "moved": "工作目录",
        "moved-account": "账号目录",
        "missing-cli": "未找到宿主",
        "failed-program": "异常退出",
    }[scenario]
    reason = {
        "expired": "launch_expired",
        "invalid-prompt": "files_unavailable",
        "moved": "cwd_not_in_project",
        "moved-account": "account_unknown",
        "missing-cli": "host_cli_missing",
        "failed-program": "host_exited",
    }[scenario]
    if scenario == "expired":
        old = time.time() - files.MAX_AGE_SECONDS - 10
        os.utime(launch.folder, times=(old, old))
    elif scenario == "invalid-prompt":
        (launch.folder / "prompt.txt").write_text("wrong prompt", encoding="utf-8")
    elif scenario == "moved":
        launch.work.rename(launch.work.with_name("moved-work"))
    elif scenario == "moved-account":
        launch.account.rename(launch.account.with_name("moved-account"))
    elif scenario == "failed-program":
        launch.env["HOST_EXIT"] = "37"
    process = launch.start()
    _, stderr = process.communicate(timeout=20)
    assert message in stderr
    assert process.returncode == (37 if scenario == "failed-program" else 1)
    saved = run_db(launch.store.finish(launch.row.id, LaunchOutcome(
        status="unknown", actual_where="terminal", reason="open_timeout",
    )))
    assert (saved.status, saved.reason) == ("failed", reason)
    assert stderr.strip() == views.view(saved, "zh").notice
    assert saved.arrived_at is None and not launch.folder.exists()
    assert len(launch.calls()) == (1 if scenario == "failed-program" else 0)
    if scenario == "failed-program":
        assert saved.detail["exit_code"] == 37
    replay = launch.start()
    assert "已使用" in replay.communicate(timeout=20)[1]
    assert replay.returncode != 0


def test_legacy_unknown_queued_and_abbreviated_ids_cannot_consume_the_launch(make_launch):
    launch = make_launch(dispatched=False)
    for launch_id in (launch.row.id.upper(), launch.row.id[:8]):
        process = launch.start(launch_id=launch_id)
        assert "完整有效" in process.communicate(timeout=20)[1]
        assert process.returncode == 1
    queued = launch.start()
    assert "已使用" in queued.communicate(timeout=20)[1]
    assert queued.returncode == 1
    run_db(launch.store.finish(launch.row.id, LaunchOutcome(
        status="unknown", actual_where="terminal", reason="open_timeout",
    )))
    process = launch.start()
    assert "已使用" in process.communicate(timeout=20)[1]
    assert process.returncode == 1
    assert launch.calls() == [] and launch.folder.is_dir()
    assert run_db(launch.store.get(launch.row.id)).status == "unknown"

    run_db(launch.store.finish(launch.row.id, LaunchOutcome(
        status="manual", actual_where="manual", detail={"command": "sh terminal.command"},
    )))
    manual = launch.start(manual=True)
    assert "已使用" in manual.communicate(timeout=20)[1]
    assert manual.returncode == 1 and not launch.calls() and launch.folder.is_dir()
    assert run_db(launch.store.get(launch.row.id)).status == "manual"


def test_window_fallback_becomes_claimable_only_by_the_manual_entry(make_launch):
    launch = make_launch()
    saved = run_db(launch.store.finish(launch.row.id, LaunchOutcome(
        status="manual", actual_where="manual", detail={"terminal_entry": True},
    )))
    assert saved.status == "manual" and saved.detail["terminal_entry"] is True
    auto = launch.start()
    assert auto.communicate(timeout=20)[1]
    assert auto.returncode == 1 and not launch.calls()
    manual = launch.start(manual=True)
    assert not manual.communicate(timeout=20)[1]
    assert manual.returncode == 0 and len(launch.calls()) == 1


@pytest.mark.parametrize(("platform", "restriction"), [("linux", None), ("win32", "platform_unsupported")])
def test_desktop_terminal_availability_and_manual_fallback_use_the_same_api(
    repo_and_client, tmp_path, monkeypatch, platform, restriction,
):
    repo, client = repo_and_client
    asyncio.get_event_loop().run_until_complete(repo.create_project(name="desktop", root_path=str(tmp_path)))
    root = tmp_path / "desktop program"
    for module in (desktop_terminal, settings, windows):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(files, "os_data_dir", lambda: tmp_path)
    monkeypatch.setattr(desktop_terminal, "program", lambda: root)
    monkeypatch.setattr(settings, "_enabled", True)
    monkeypatch.setattr(settings, "_unavailable", restriction)
    monkeypatch.setattr(launch_arrivals, "_pending", False)
    monkeypatch.setattr(launch_arrivals, "_revision", 0)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    settings.start({}, restriction)
    dispatched = []

    async def available():
        return True

    async def dispatch(entry, launch_id, *, focus, deadline):
        assert entry == root / "aiteam-host" and focus is False
        recorded = await SessionLaunchStore(repo.db_url).get(launch_id)
        assert recorded.status == "preparing" and recorded.detail["terminal_entry"] is True
        dispatched.append(launch_id)
        return "unavailable"

    monkeypatch.setattr(system_terminal, "available", available)
    monkeypatch.setattr(system_terminal, "dispatch", dispatch)

    methods = client.get("/api/settings/session-launch").json()["data"]["methods"]
    assert methods == {"orca": "platform_unsupported", "terminal": None, "manual": None}
    assert not dispatched
    response = client.post("/api/session-launches", json={
        "host": "codex", "cwd": str(tmp_path), "prompt": _PROMPT, "where": "terminal", "focus": False,
    })
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert dispatched == [result["id"]]
    assert result["status"] == "manual" and result["actual_where"] == "manual"
    assert result["manual_command"].endswith(f" launch --manual {result['id']}")
    assert result["manual_command"].startswith("& ") == (platform == "win32")
    assert result == client.get(f"/api/session-launches/{result['id']}").json()["data"]


@pytest.mark.parametrize("manual", [False, True], ids=["terminal", "manual"])
def test_packaged_launch_allows_a_host_to_import_from_its_project(make_launch, manual):
    # Given a launch registered in an isolated installation, with the interpreter
    # flags and environment that a stable desktop launcher supplies.
    from aiteam.desktop import layout

    launch = make_launch(manual=manual)
    root = layout.user_root()
    version = root / "versions" / "fixture"
    version.mkdir(parents=True)
    env = launch.env.copy()
    data, database = (env.pop(key) for key in ("AITEAM_DATA_DIR", "AITEAM_DB_PATH"))
    (root / "installation.json").write_text(json.dumps({
        "schema": 1, "initialized": True, "data_dir": data, "database": database,
        "executable": str(root / "fixture-shell"),
    }), encoding="utf-8")
    source = env.pop("PYTHONPATH")
    env.pop("PYTHONIOENCODING")
    env.update(dict.fromkeys(_BUNDLED_FLAGS, "1"))
    env.update(AITEAM_DESKTOP_ROOT=str(root), AITEAM_DESKTOP_VERSION_DIR=str(version),
               AITEAM_BUILD_ID=version.name, CHECK_PROJECT_PYTHON="1")
    (launch.work / "colocated.py").write_text("value = 'project module imported'\n", encoding="utf-8")
    (launch.work / "main.py").write_text(
        "import os\nimport colocated\n"
        f"assert not set({_BUNDLED_FLAGS!r}).intersection(os.environ)\n"
        "print(colocated.value)\n",
        encoding="utf-8",
    )

    # When the fixed terminal or explicit manual command starts the host.
    module, arguments = (("aiteam", ["launch", "--manual"]) if manual else
                         ("aiteam.desktop.host", ["open-session"]))
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", _PACKAGED_ENTRY, source, module,
         *arguments, launch.row.id],
        cwd=launch.work.parent, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=20, check=False,
    )

    # Then Python in the new session uses ordinary project imports and the
    # original record is consumed once in the appropriate terminal.
    assert result.returncode == 0, result.stderr
    assert result.stdout == "project module imported\n"
    seen, = launch.calls()
    assert seen["args"][-1].partition("\n")[2] == _PROMPT
    saved = run_db(launch.store.get(launch.row.id))
    assert (saved.status, saved.actual_where) == ("opened", "manual" if manual else "terminal")
    assert not launch.folder.exists()
