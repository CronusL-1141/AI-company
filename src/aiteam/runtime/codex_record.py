"""The Codex helper's private process receipt, including pre-lock installations."""

from __future__ import annotations

import json
import os
from pathlib import Path

import psutil

from aiteam.api_port import loopback_address
from aiteam.runtime.identity import API_APP
from aiteam.services import managed_paths


def load(root: Path, path: Path) -> dict | None:
    """Read the receipt without following a link below the pinned runtime root."""
    state = managed_paths.inspect(root, path, limit=64 * 1024)
    if state.kind == "absent":
        return None
    if state.kind == "file":
        data = json.loads(state.data)
        if isinstance(data, dict):
            return data
    raise ValueError(f"无法读取所属进程记录: {path}")


def matches(process: psutil.Process, data: dict, command: list[str]) -> bool:
    """The helper may be between recording its identity and executing the API."""
    if type(data.get("pid")) is not int or type(data.get("uid")) is not int:
        return False
    expected = data.get("command")
    # Framework Python on macOS rewrites argv[0] to its app executable.
    return (
        process.pid == data["pid"] and process.pid != os.getpid()
        and process.uids().real == os.getuid() == data["uid"]
        and process.create_time() == data.get("created")
        and len(command) > 1
        and (command == data.get("launch_command") or isinstance(expected, list) and command[1:] == expected[1:])
        and process.is_running()
    )


def _recorded_launch(launch: object, script: Path, path: Path, target: str, command: list[str]) -> bool:
    """The old _child recorded both its own invocation and the post-exec command."""
    if not isinstance(launch, list) or len(launch) != 7 or not all(isinstance(arg, str) for arg in launch):
        return False
    if launch[:5] != [command[0], str(script), "_child", str(path), target]:
        return False
    original = json.loads(launch[5])
    return (isinstance(original, list) and original[1:] == command[1:] and isinstance(original[0], str)
            and Path(original[0]).is_absolute()
            and json.loads(launch[6]) == [int(command[6])])


def verified_legacy_launch(process: psutil.Process, command: list[str], url: str, code_root: Path) -> bool:
    """Match the released helper's inherited socket, log and original child receipt."""
    if os.name != "posix" or len(command) != 12:
        return False
    fd = command[6]
    if not fd.isdecimal() or command[1:] != [
        "-m", "uvicorn", API_APP, "--factory", "--fd", fd, "--log-level", "warning",
        "--no-access-log", "--timeout-graceful-shutdown", "5",
    ]:
        return False
    # The operator could choose any runtime directory. The released launcher
    # sent stderr to api.log beside api.json, even for a non-default Codex home.
    logs = {Path(f.path) for f in process.open_files() if f.fd in (2, -1) and Path(f.path).name == "api.log"}
    if len(logs) != 1:
        return False
    path = logs.pop().with_name("api.json")
    data = load(path.parent, path)
    if not data or data.get("command") != command or not matches(process, data, command):
        return False
    target = data.get("target")
    if not isinstance(target, str) or target != process.environ().get("AITEAM_API_URL"):
        return False
    if loopback_address(target) != loopback_address(url):
        return False
    script = code_root.parent / "scripts" / "codex_runtime.py"
    return _recorded_launch(data.get("launch_command"), script, path, target, command)
