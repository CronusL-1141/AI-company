from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import pytest

from aiteam.api import codex_vscode

pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="local editor bridge")
THREAD = "3af6be74-166f-4a4e-b7a2-4ae32a63606f"
SESSION = "0123456789abcdef"


@pytest.fixture
def directory() -> Iterator[Path]:
    # BSD sockets require a shorter directory name than pytest's default.
    with tempfile.TemporaryDirectory(prefix="aiteam-vscode-test-", dir="/tmp") as root:
        yield Path(root)


@contextmanager
def serve(directory: Path, payload: dict, *, pid: int | None = None) -> Iterator[Path]:
    endpoint = directory / f"{pid or os.getpid()}-{SESSION}.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(endpoint))
        endpoint.chmod(0o600)
        server.listen()
        server.settimeout(2)

        def reply() -> None:
            try:
                connection, _ = server.accept()
                with connection:
                    connection.sendall(json.dumps(payload).encode())
            except OSError:
                pass

        worker = Thread(target=reply, daemon=True)
        worker.start()
        try:
            yield endpoint
        finally:
            worker.join(timeout=3)
            endpoint.unlink()


def response(workspace: Path | None, *tabs: dict, pid: int | None = None) -> dict:
    return {
        "protocol": 1, "pid": pid or os.getpid(), "session": SESSION,
        "workspaceRoot": str(workspace) if workspace else None, "tabs": list(tabs),
    }


def test_discovery_reports_a_live_editor_snapshot(directory: Path, tmp_path: Path) -> None:
    thread = {"slot": 3, "threadId": THREAD, "source": "thread-uri", "active": True}
    draft = {"slot": 9, "threadId": None, "source": "unbound-editor", "active": False}
    with serve(directory, response(tmp_path, thread, draft)):
        bound, unbound = codex_vscode.read_vscode_tabs(directory)

    assert (bound.thread_id, bound.cwd, bound.cwd_kind, bound.codex_home) == (THREAD, tmp_path, "workspace", None)
    assert (bound.launch_source, bound.mode, bound.pid, bound.active) == ("vscode", "app-server", os.getpid(), True)
    assert bound.reason == "vscode_thread_uri"
    assert bound.process_start_token > 0
    assert bound.window_id != unbound.window_id
    assert (unbound.thread_id, unbound.reason, unbound.active) == (None, "vscode_unbound_editor", False)
    assert codex_vscode.read_vscode_tabs(directory) == ()


def test_a_live_socket_cannot_claim_another_process(directory: Path, tmp_path: Path) -> None:
    own_parent = os.getppid()
    tab = {"slot": 1, "threadId": THREAD, "source": "thread-uri", "active": True}
    with serve(directory, response(tmp_path, tab, pid=own_parent), pid=own_parent):
        assert codex_vscode.read_vscode_tabs(directory) == ()


def test_unbound_tabs_need_a_proven_workspace(directory: Path) -> None:
    draft = {"slot": 9, "threadId": None, "source": "unbound-editor", "active": True}
    with serve(directory, response(None, draft)):
        assert codex_vscode.read_vscode_tabs(directory) == ()


def test_session_record_and_payload_must_match(directory: Path, tmp_path: Path) -> None:
    tab = {"slot": 3, "threadId": THREAD, "source": "thread-uri", "active": True}
    with serve(directory, {**response(tmp_path, tab), "session": "f" * 16}):
        assert codex_vscode.read_vscode_tabs(directory) == ()
