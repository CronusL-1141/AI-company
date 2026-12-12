import json
import os
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from desktop.probes.linux.launch_plan import Graphics, plan_terminal
from desktop.probes.linux.tools_probe import STUB

pytestmark = pytest.mark.skipif(os.name != "posix", reason="探针使用 POSIX 进程组和管道")

LAUNCH_ID = "40708023-5d3e-49b0-899b-50dbe15153e0"
API_STUB = """
import json
import subprocess
import sys

argv, env, read_fd, write_fd = json.loads(sys.argv[1])
subprocess.Popen(argv, env=env, stdin=read_fd, stdout=write_fd, start_new_session=True)
sys.stdin.read()
"""


def read_receipt(pipe):
    readable, _, _ = select.select([pipe], [], [], 10)
    assert readable, "P did not answer"
    return json.loads(pipe.readline())


def test_terminal_stub_answers_after_api_process_group_stops(tmp_path):
    stub_dir = tmp_path / "目录 with spaces and 'quotes'"
    stub_dir.mkdir()
    stub = stub_dir / STUB.name
    shutil.copy2(STUB, stub)
    terminal = tmp_path / "gnome-terminal"
    terminal.write_text(
        '#!/bin/sh\n[ "$1" = "--window" ] && [ "$2" = "--" ] || exit 2\nshift 2\nexec "$@"\n',
        encoding="utf-8",
    )
    terminal.chmod(0o700)
    env = {
        "DISPLAY": ":3",
        "HOME": str(tmp_path),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
        "AITEAM_B0_TEST_IDENTITY": "api-stub",
    }
    plan = plan_terminal(
        LAUNCH_ID,
        stub=stub,
        api_graphics=Graphics(env, x11=True),
        manager_graphics=None,
        managed_api=False,
        find_terminal={"gnome-terminal": str(terminal)}.get,
        default_terminal_id=lambda *_: None,
    )

    input_read, input_write = os.pipe()
    output_read, output_write = os.pipe()
    try:
        with subprocess.Popen(
            [sys.executable, "-c", API_STUB, json.dumps([plan.argv, plan.environment, input_read, output_write])],
            env=env,
            stdin=subprocess.PIPE,
            pass_fds=(input_read, output_write),
            start_new_session=True,
        ) as api:
            try:
                os.close(input_read)
                os.close(output_write)
                input_read = output_write = None
                with os.fdopen(output_read, "rb", buffering=0) as receipts:
                    output_read = None
                    ready = read_receipt(receipts)
                    assert ready["phase"] == "ready"
                    assert ready["argv"] == ["open-session", LAUNCH_ID]
                    assert ready["session"] == ready["pid"] != api.pid
                    assert ready["probe_identity_inherited"] is False

                    os.killpg(api.pid, signal.SIGTERM)
                    assert api.wait(timeout=10) == -signal.SIGTERM
                    os.write(input_write, b"ping\n")
                    assert read_receipt(receipts) == {"phase": "pong", "launch_id": LAUNCH_ID}
                    readable, _, _ = select.select([receipts], [], [], 10)
                    assert readable and receipts.read(1) == b""
            finally:
                if api.poll() is None:
                    api.terminate()
    finally:
        for fd in (input_read, input_write, output_read, output_write):
            if fd is not None:
                os.close(fd)
