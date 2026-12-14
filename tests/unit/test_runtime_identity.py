"""Process identity on canonical and compatibility API commands."""

import os
import subprocess
import sys
import time
from unittest.mock import Mock

import psutil
import pytest

from aiteam.runtime import identity


@pytest.mark.parametrize(("args", "expected"), [
    (["python", "-m", "aiteam.runtime.serve", "--fd", "3"], True),
    (["python", "-m", "aiteam.runtime.serve_extra"], False),
    (["python", "-m", "uvicorn", "aiteam.api.app:create_app", "--port", "43123"], True),
    (["python", "-m", "uvicorn", "--reload", "aiteam.api.app:create_app"], True),
    (["python", "-m", "uvicorn", "aiteam.api.app:create_app", "--workers", "2"], True),
    (["uvicorn", "aiteam.api.app:create_app", "--factory"], True),
    (["/usr/bin/python3", "/usr/local/bin/uvicorn", "--workers", "2", "aiteam.api.app:create_app"], True),
    (["uvicorn.exe", "aiteam.api.app:create_app"], True),
    (["/usr/bin/python3", "/usr/local/bin/aiteam", "up", "--api-port", "8000"], True),
    (["/usr/bin/python3", "/usr/local/bin/aiteam", "up", "--reload"], True),
    (["aiteam", "up"], True),
    (["python.exe", "aiteam.exe", "up"], True),
    (["python", "aiteam-script.py", "up"], True),
    (["python", "-m", "aiteam.cli.app", "up"], True),
    (["/usr/bin/python3", "-m", "aiteam", "up"], True),
    (["python3", "-m", "aiteam", "up", "--api-port", "8001", "--no-dashboard"], True),
    (["python3", "-m", "aiteam", "status"], False),
    (["python3", "-m", "aiteam"], False),
    (["python", "-m", "uvicorn", "other.app:create_app"], False),
    (["python", "-m", "unrelated_server", "aiteam.api.app:create_app"], False),
    (["/usr/bin/python3", "/usr/local/bin/aiteam", "status"], False),
    (["/usr/bin/python3", "/usr/local/bin/aiteam"], False),
    (["python", "-m", "aiteam.mcp.entry"], False),
    (["python", "-c", "from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=5)",
      "--multiprocessing-fork"], False),
    (["vim", "aiteam.api.app:create_app"], False),
    (["python", "-c", "import time; time.sleep(30)"], False),
    (["python"], False),
    ([], False),
], ids=lambda value: (" ".join(value)[:60] or "empty") if isinstance(value, list) else None)
def test_api_command_recognizes_product_launch_forms(args, expected):
    assert identity.is_api_command(args) is expected


@pytest.mark.parametrize("missing_psutil", [False, True])
def test_classify_real_processes(tmp_path, monkeypatch, missing_psutil):
    """Our API form is ours with its birth time; a live or exited other process is not ours."""
    if missing_psutil:
        if os.name != "posix":
            pytest.skip("POSIX ps fallback")
        monkeypatch.setattr(identity, "psutil", None)
    if "aiteam" in sys.executable.lower():
        pytest.skip("A command naming the OS outside the launch forms is uncertain")
    (tmp_path / "uvicorn.py").write_text(
        "import pathlib, time; pathlib.Path('ready').touch(); time.sleep(30)\n"
    )
    ours = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--reload"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)},
    )
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait(timeout=10)
    try:
        for _ in range(500):
            if (tmp_path / "ready").exists():
                break
            time.sleep(0.01)
        else:
            pytest.fail("Process fixture did not become ready")
        verdict, created = identity.classify_api_process(ours.pid)
        assert verdict == identity.OURS
        assert abs(created - psutil.Process(ours.pid).create_time()) < 2
        assert identity.classify_api_process(other.pid) == (identity.NOT_OURS, None)
        assert identity.classify_api_process(exited.pid) == (identity.NOT_OURS, None)
    finally:
        for proc in (ours, other):
            proc.terminate()
            proc.wait(timeout=5)


@pytest.mark.parametrize(("case", "expected"), [
    ("other_owner", "not_ours"),
    ("zombie", "not_ours"),
    ("vanished", "not_ours"),
    ("access_denied", "unknown"),
    ("empty_command", "unknown"),
    ("other_uvicorn_app", "not_ours"),
    ("unlisted_api_form", "unknown"),
    ("own_launcher", "unknown"),
    ("multiprocessing_worker", "unknown"),
])
def test_classify_with_psutil(monkeypatch, case, expected):
    """Not ours needs evidence: a command outside the launch forms that names the OS, or
    a multiprocessing worker (an API's --reload or --workers child), may be the API."""
    process = Mock()
    process.status.return_value = psutil.STATUS_RUNNING
    process.is_running.return_value = True
    process.uids.return_value = Mock(real=os.getuid() if hasattr(os, "getuid") else 0)
    process.cmdline.return_value = ["python", "-c", "pass"]
    if case == "other_uvicorn_app":
        process.cmdline.return_value = ["/usr/bin/python3", "/usr/local/bin/uvicorn", "main:app", "--port", "8000"]
    elif case == "unlisted_api_form":
        process.cmdline.return_value = ["python", "-u", "-m", "uvicorn", "aiteam.api.app:create_app"]
    elif case == "own_launcher":
        process.cmdline.return_value = ["python", "/opt/AITeam/serve.py"]
    elif case == "multiprocessing_worker":
        process.cmdline.return_value = ["python", "-c", "from multiprocessing.spawn import spawn_main; "
                                         "spawn_main(tracker_fd=5, pipe_handle=7)", "--multiprocessing-fork"]
    elif case == "other_owner":
        if not hasattr(os, "getuid"):
            pytest.skip("POSIX owner check")
        process.uids.return_value = Mock(real=os.getuid() + 1)
        process.cmdline.return_value = ["python", "-m", "uvicorn", "aiteam.api.app:create_app"]
    elif case == "zombie":
        process.status.return_value = psutil.STATUS_ZOMBIE
    elif case == "vanished":
        process.cmdline.side_effect = psutil.NoSuchProcess(222)
    elif case == "access_denied":
        process.cmdline.side_effect = psutil.AccessDenied(222)
    elif case == "empty_command":
        process.cmdline.return_value = []
    monkeypatch.setattr(psutil, "Process", Mock(return_value=process))
    assert identity.classify_api_process(222) == (expected, None)
    assert identity.api_process_identity(222) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX ps fallback")
@pytest.mark.parametrize(("case", "expected"), [
    ("other_owner", "not_ours"),
    ("zombie", "not_ours"),
    ("foreign_command", "not_ours"),
    ("spaced_interpreter", "unknown"),
    ("unbalanced_quote", "unknown"),
    ("truncated", "unknown"),
    ("ps_failed", "unknown"),
    ("multiprocessing_worker", "unknown"),
])
def test_classify_with_ps_fallback(monkeypatch, case, expected):
    monkeypatch.setattr(identity, "psutil", None)
    monkeypatch.setattr(identity, "process_exists", lambda pid: True)
    uid, stat, command = os.getuid(), "S", "/usr/bin/python3 -c import time; time.sleep(30)"
    if case == "other_owner":
        uid, command = os.getuid() + 1, "/usr/bin/python3 -m uvicorn aiteam.api.app:create_app"
    elif case == "zombie":
        stat = "Z"
    elif case == "spaced_interpreter":
        # argv[0] "/opt/my env/python" is indistinguishable from two arguments.
        command = "/opt/my env/python -m uvicorn aiteam.api.app:create_app"
    elif case == "unbalanced_quote":
        command = "/opt/it's/python -m uvicorn aiteam.api.app:create_app"
    elif case == "multiprocessing_worker":
        command = "/usr/bin/python3 -c from multiprocessing.spawn import spawn_main --multiprocessing-fork"
    line = f"{uid} {stat} Mon Sep 28 10:00:00 2026 {command}\n"
    if case == "truncated":
        line = f"{uid} {stat}\n"
    run = Mock(return_value=Mock(stdout=line))
    if case == "ps_failed":
        run.side_effect = subprocess.CalledProcessError(1, "/bin/ps")
    monkeypatch.setattr(subprocess, "run", run)
    assert identity.classify_api_process(222) == (expected, None)


def test_classify_ps_fallback_reads_our_birth_time(monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX ps fallback")
    monkeypatch.setattr(identity, "psutil", None)
    monkeypatch.setattr(identity, "process_exists", lambda pid: True)
    line = f"{os.getuid()} S Mon Sep 28 10:00:00 2026 /usr/bin/python3 /usr/local/bin/aiteam up\n"
    monkeypatch.setattr(subprocess, "run", Mock(return_value=Mock(stdout=line)))
    verdict, created = identity.classify_api_process(222)
    assert verdict == identity.OURS
    assert created == time.mktime(time.strptime("Mon Sep 28 10:00:00 2026", "%a %b %d %H:%M:%S %Y"))


@pytest.mark.parametrize("value", ["0", "-1", "junk"])
def test_compatibility_pid_record_rejects_invalid_value(tmp_path, monkeypatch, value):
    record = tmp_path / "api.pid"
    record.write_text(value)
    monkeypatch.setattr(identity, "_PID_FILE", str(record))
    with pytest.raises(ValueError):
        identity.read_pid_record()


def test_atomic_pid_publish_failure_keeps_previous_record(tmp_path, monkeypatch):
    record = tmp_path / "api.pid"
    monkeypatch.setattr(identity, "_PID_FILE", str(record))
    identity.write_api_pid(111)
    with monkeypatch.context() as replace:
        replace.setattr(os, "replace", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            identity.write_api_pid(222)
    assert identity.read_pid_record()[0] == 111
    assert list(tmp_path.iterdir()) == [record]


def test_api_argv_from_a_different_executable_is_unverified(monkeypatch):
    process = Mock()
    process.status.return_value = psutil.STATUS_RUNNING
    process.uids.return_value = Mock(real=os.getuid() if hasattr(os, "getuid") else 0)
    process.cmdline.return_value = ["echo", "-m", "aiteam.runtime.serve"]
    process.exe.return_value = "/bin/echo"
    monkeypatch.setattr(psutil, "Process", Mock(return_value=process))
    assert identity.classify_api_process(222) == (identity.UNKNOWN, None)
