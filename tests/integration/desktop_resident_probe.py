"""Run under an installed interpreter. Substitute the OS job manager only, never launch the UI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import httpx
import psutil

from aiteam import paths, runtime
from aiteam.desktop import install, layout, login_state, maintenance, resident, resident_manager
from aiteam.runtime import identity, registry


class Jobs:
    def __init__(self, root: Path):
        self.root = root
        self.child = None
        self.process = None
        self.pids = []

    def inspect(self, root: Path) -> dict:
        assert root == self.root
        registered = self.child is not None
        running = registered and self.child.poll() is None
        reason = "running" if running else ("stopped" if registered else "missing")
        return {"registered": registered, "running": running, "available": True,
                "reason": reason, "message": "", "platform": sys.platform}

    def enable(self, root: Path) -> None:
        assert root == self.root and self.child is None
        names = ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "LOCALAPPDATA", "XDG_DATA_HOME", "PATH")
        # No inherited AITEAM_* variables. The job must get its binding from the installed program.
        self.child = subprocess.Popen([layout.executable(root, "aiteam-host"), "resident"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      env={name: os.environ[name] for name in names})
        self.process = psutil.Process(self.child.pid)
        self.pids.append(self.child.pid)

    def disable(self, root: Path) -> None:
        assert root == self.root and self.child is not None
        if self.child.poll() is None:
            assert self.process is not None and self.process.pid == self.child.pid
            # psutil rechecks the birth of this job before it sends a signal.
            try:
                self.process.terminate()
            except psutil.NoSuchProcess:
                pass
        try:
            self.child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.child.wait(timeout=10)
            raise
        self.child = None
        self.process = None


def _refuse(*_args, **_kwargs):
    raise AssertionError("No OS registration is allowed in the installed program test")


def check_loopback_listener(pid: int, url: str) -> None:
    if sys.platform != "darwin":
        return
    host, port = registry.local_address(url)
    sockets = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
        timeout=15, text=True, encoding="utf-8",
    ).splitlines()
    assert [row[1:] for row in sockets if row.startswith("n")] == [f"{host}:{port}"], sockets


def _verify_service(jobs: Jobs, url: str, build_id: str) -> None:
    active = layout.selected_version(jobs.root)
    assert active.name == build_id
    service = runtime.inspect()
    assert service.ok and service.url == url and service.pid == jobs.child.pid, service
    assert service.manager == "resident" and service.build_id == build_id
    db = install.database_path(jobs.root)
    assert Path(service.db_path) == db
    saved = registry.load(db)
    process = psutil.Process(service.pid)
    assert service.created_at == saved.created_at == process.create_time()
    assert service.pid == saved.pid and saved.manager == "resident" and saved.url == url
    assert saved.provider == service.provider and saved.provider.kind == "desktop"
    assert Path(saved.provider.python).samefile(layout.interpreter(active))
    prefix = (active / "python").resolve()
    assert Path(saved.provider.code_root).resolve().is_relative_to(prefix)
    assert Path(process.exe()).resolve().is_relative_to(prefix)
    check_loopback_listener(service.pid, url)
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        assert client.get("/tasks").content == (active / "dashboard/index.html").read_bytes()


def _verify_task(jobs: Jobs, url: str, task_id: str, build_id: str) -> None:
    _verify_service(jobs, url, build_id)
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        saved = client.get(f"/api/tasks/{task_id}").raise_for_status().json()
        assert saved["data"]["title"] == "keep-me"


@contextmanager
def _isolated_jobs(root: Path):
    jobs = Jobs(root)
    resident_manager._registration = _refuse
    resident_manager.inspect = jobs.inspect
    resident_manager.enable = jobs.enable
    resident_manager.disable = jobs.disable
    try:
        yield jobs
    finally:
        if jobs.child is not None:
            jobs.disable(root)


def _cli(*arguments: str) -> dict:
    from aiteam.cli.app import app

    with redirect_stdout(io.StringIO()) as captured:
        app(args=list(arguments), standalone_mode=False)
    return json.loads(captured.getvalue())


def _check_fixture(root: Path, port: int) -> None:
    home = Path.home()
    temp = Path(os.environ["TMPDIR"]).resolve()
    assert home.parent == temp == Path.cwd().parent
    assert layout.user_root() == root and root.is_relative_to(home)
    assert identity.pid_record_path().resolve().parent == temp
    assert paths.api_port_file().is_relative_to(home) and paths.api_port_file().read_text() == str(port)
    assert 1024 < port <= 65535 and port != paths.DEFAULT_API_PORT
    assert Path(sys.executable).resolve().is_relative_to(layout.running_version())


def _first_setup(root: Path, port: int, shell: Path) -> None:
    assert shell.is_file() and shell.parent == Path.cwd().parent
    with _isolated_jobs(root) as jobs:
        setup = _cli("desktop", "setup", "--application", str(shell), "--json")
        assert setup["ok"] and setup["resident"]["enabled"], setup
        assert setup["resident"]["registered"] and setup["resident"]["running"], setup
        _verify_service(jobs, paths.api_url_for(port), setup["build_id"])
        opened = _host("dashboard")
        assert opened["url"] == paths.api_url_for(port) + "/tasks"
        assert runtime.inspect().pid == jobs.child.pid and len(jobs.pids) == 1
        assert runtime.apply("stop").paused and jobs.child is None


def _host(*arguments: str) -> dict:
    host = layout.executable(layout.user_root(), "aiteam-host")
    env = {key: value for key, value in os.environ.items() if not key.startswith("AITEAM_DESKTOP_")
           and key != "AITEAM_BUILD_ID"}
    output = subprocess.check_output([host, *arguments], env=env, stdin=subprocess.DEVNULL, timeout=45, text=True)
    return json.loads(output)


def _switch(root: Path, port: int, checkout: Path, python: Path) -> None:
    url = paths.api_url_for(port)
    before = runtime.inspect()
    assert before.state == "running" and before.url == url and before.provider.kind == "source", before
    assert login_state.preference(root) is None
    with _isolated_jobs(root) as jobs:
        switched = _cli("desktop", "switch", "--to", "package", "--json")
        assert switched["ok"] and switched["provider"] == "package", switched
        _verify_service(jobs, url, switched["build_id"])
        managed = jobs.process
        assert managed.pid != before.pid
        switched = _cli("desktop", "switch", "--to", "source", "--root", str(checkout),
                        "--python", str(python), "--json")
        assert switched["ok"] and switched["provider"] == "source" and jobs.child is None, switched
        assert len(jobs.pids) == 1 and not managed.is_running()


def _restart(root: Path, port: int, update: Path | None) -> None:
    assert install.database_path(root).is_relative_to(Path.home())
    active = layout.selected_version(root)
    url = paths.api_url_for(port)
    with _isolated_jobs(root) as jobs:
        first = resident.initialize(root)
        assert not first["enabled"] and not first["registered"] and jobs.child is None, first
        initial = resident.set_enabled(root, True)
        assert initial["running"] and initial["registered"], initial
        with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
            project = client.post("/api/projects", json={"name": "Resident", "root_path": str(Path.cwd())})
            project_id = project.raise_for_status().json()["data"]["id"]
            task = client.post(f"/api/projects/{project_id}/tasks", json={"title": "keep-me"})
            task_id = task.raise_for_status().json()["data"]["id"]
        _verify_task(jobs, url, task_id, active.name)
        if update:
            target = layout.selected_version(update)
            assert target.name != active.name
            assert maintenance.run("update", payload=update)["ok"]
            _verify_task(jobs, url, task_id, target.name)
            assert maintenance.run("rollback")["ok"]
            _verify_task(jobs, url, task_id, active.name)
            print("Managed upgrade and rollback", active.name, target.name, active.name)
        for action in ("restart", "start"):
            if action == "start":
                assert runtime.apply("stop").paused
                assert not jobs.child and runtime.ensure().reason == "paused"
            changed = runtime.apply(action, timeout=45)
            assert changed.ok and changed.pid == jobs.child.pid, changed
            _verify_task(jobs, url, task_id, active.name)
        assert runtime.apply("stop").paused and jobs.child is None
        assert len(set(jobs.pids)) == len(jobs.pids) == (5 if update else 3)
        print("Installed foreground API, one database and port, distinct PIDs", active.name, jobs.pids)


if __name__ == "__main__":
    action, raw_root, raw_port, *args = sys.argv[1:]
    root, port = Path(raw_root), int(raw_port)
    _check_fixture(root, port)
    if action == "first-setup":
        _first_setup(root, port, Path(args[0]))
    elif action == "switch":
        _switch(root, port, *map(Path, args))
    else:
        assert action == "restart"
        _restart(root, port, Path(args[0]) if args else None)
