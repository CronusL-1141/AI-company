"""Use the registered launcher's environment and hand it an already bound listener."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import psutil
import pytest
from testlib import python_launcher

from aiteam.paths import API_HOST, api_url_for, open_api
from aiteam.runtime import process, provider, registry
from aiteam.types import RuntimeProvider, RuntimeStatus


def test_child_environment_is_bound_to_provider_and_database(monkeypatch, tmp_path):
    code = tmp_path / "target" / "site-packages"
    target = RuntimeProvider(kind="package", code_root=str(code), python=sys.executable)
    monkeypatch.setenv("AITEAM_API_URL", "http://outside.invalid:8000")
    monkeypatch.setenv("AITEAM_RUNTIME_URL", "http://outside.invalid:8000")
    monkeypatch.setenv("AITEAM_BUILD_ID", "client-build")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "session-token")
    monkeypatch.setenv("CODEX_THREAD_ID", "session-thread")
    monkeypatch.setenv("PYTHONHOME", "/other/python")
    monkeypatch.setenv("PYTHONPATH", "/other/code")
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    monkeypatch.setenv("UVICORN_WORKERS", "5")
    monkeypatch.setenv("AITEAM_DATA_DIR", "relative-state")
    monkeypatch.chdir(tmp_path)

    env = process.child_env(tmp_path / "actual.db", provider=target)

    assert env["AITEAM_DB_PATH"] == str(tmp_path / "actual.db")
    assert env["AITEAM_DATA_DIR"] == str(tmp_path / "relative-state")
    assert env["AITEAM_RUNTIME_MANAGER"] == "on_demand"
    assert env["PYTHONPATH"] == str(code)
    assert env["PYTHONSAFEPATH"] == "1"
    assert process.working_directory(target) == code
    assert {"AITEAM_API_URL", "AITEAM_RUNTIME_URL", "AITEAM_BUILD_ID", "PYTHONHOME",
            "CLAUDE_CODE_MESSAGING_TOKEN", "CODEX_THREAD_ID", "WEB_CONCURRENCY",
            "UVICORN_WORKERS"}.isdisjoint(env)


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX descriptor inheritance")
def test_detached_process_runs_registered_code_with_inherited_socket(monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", provider.current().code_root)
    supplied = tmp_path / "installed"
    package = supplied / "aiteam"
    (package / "runtime").mkdir(parents=True)
    (package / "api").mkdir()
    (package / "__init__.py").touch()
    (package / "api" / "app.py").touch()
    (package / "runtime" / "serve.py").write_text(
        "import json, os, socket, sys\n"
        "from pathlib import Path\n"
        "fd = int(sys.argv[sys.argv.index('--fd') + 1])\n"
        "with socket.socket(fileno=fd) as listener:\n"
        "    with socket.create_connection(listener.getsockname(), timeout=2), listener.accept()[0]:\n"
        "        pass\n"
        "    print(json.dumps([__file__, listener.getsockname()[1], os.environ['AITEAM_DB_PATH']]),"
        " file=sys.stderr)\n",
        encoding="utf-8",
    )
    database = tmp_path / "explicit.db"
    registered = RuntimeProvider(kind="package", code_root=str(supplied), python=sys.executable)
    monkeypatch.setattr(
        registry, "load", lambda db: RuntimeStatus(ok=True, state="stopped", db_path=str(db), provider=registered),
    )

    with socket.socket() as occupied:
        occupied.bind((API_HOST, 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        with pytest.raises(OSError):
            process.spawn(port, db_path=database)
        assert not process.stderr_path().exists()

    child = process.spawn(0, db_path=database)
    try:
        deadline = time.monotonic() + 15
        while child.running() and time.monotonic() < deadline:
            time.sleep(0.05)
        with socket.socket() as successor:
            # The exit code is still kept, the port is not.
            successor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            successor.bind((API_HOST, child.port))
        assert child.release() == 0
    finally:
        _stop(child)
    actual_code, actual_port, actual_db = json.loads(process.stderr_path().read_text(encoding="utf-8"))
    assert actual_code == str(package / "runtime" / "serve.py")
    assert actual_port == child.port > 0
    assert actual_db == str(database)
    assert child.args[:7] == [
        sys.executable, "-m", "aiteam.runtime.serve", "--host", API_HOST, "--port", str(actual_port),
    ]


@pytest.mark.skipif(os.name == "nt", reason="Windows starts the API without detach.py")
def test_detaching_the_api_writes_no_bytecode(tmp_path):
    """The desktop package's Python is among the files its uninstall must find unchanged."""
    bytecode = tmp_path / "bytecode"  # instead of beside the library, where this Python has its own already
    python = python_launcher(tmp_path / "python", "-X", f"pycache_prefix={bytecode}")
    with (tmp_path / "stderr").open("wb") as stderr:
        process.ServiceProcess(["/bin/echo"], python=str(python), port=0, cwd=tmp_path, stderr=stderr,
                               env=process.child_env(tmp_path / "os.db")).release()
    assert not bytecode.exists()


def test_listening_api_publishes_its_actual_installation_before_first_request(monkeypatch, tmp_path):
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", "AITEAM_DATA_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    # Two installations share a Python. The registered installation has its own
    # imported version and should win even if the caller advertises different code.
    supplied = tmp_path / "other-install" / "src"
    source = Path(provider.current().code_root)
    shutil.copytree(source / "aiteam", supplied / "aiteam", ignore=shutil.ignore_patterns("__pycache__"))
    (supplied / "aiteam" / "__init__.py").write_text('__version__ = "8.7.6"\n', encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(source))
    database = tmp_path / "selected.sqlite"
    target = RuntimeProvider(kind="source", code_root=str(supplied), python=sys.executable)
    registry.save(database, RuntimeStatus(ok=True, state="stopped", provider=target))

    child = process.spawn(0, db_path=database)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and child.running():
            record = registry.load(database)
            if record and record.pid == child.pid:
                break
            time.sleep(0.05)
        else:
            pytest.fail(process.stderr_path().read_text(encoding="utf-8", errors="replace"))

        assert record.state == "running"
        assert record.url == api_url_for(child.port)
        assert record.created_at and database.exists()
        with open_api(record.url + "/api/health", timeout=5) as response:
            health = json.load(response)
        assert health["version"] == "8.7.6"
        assert health["provider"]["code_root"] == str(supplied)
        assert health["pid"] == child.pid
        assert health["manager"] == "on_demand"
        assert health["db_path"] == str(database)
        if os.name == "posix":
            # Started from this process, yet outside its process tree, leading a session of its own.
            assert child.pid not in {descendant.pid for descendant in psutil.Process().children(recursive=True)}
            assert os.getsid(child.pid) == os.getpgid(child.pid) == child.pid
    finally:
        _stop(child)


def _stop(child: process.ServiceProcess) -> None:
    child.release()
    if child.running():
        child.process.terminate()
        try:
            child.process.wait(timeout=10)
        except psutil.TimeoutExpired:
            child.process.kill()
            child.process.wait(timeout=10)
