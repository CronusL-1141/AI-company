"""Finish a program change that was cut off, before anything connects to its service."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

from aiteam.desktop import adapters, install, layout
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider
from aiteam.runtime.process import stderr_path
from aiteam.runtime.readiness import failure
from aiteam.runtime.registry import same_database
from aiteam.types import DesktopOperation, RuntimeStatus

logger = logging.getLogger(__name__)

UPDATING = "AI Team OS 正在更新，几秒后恢复，请稍后重试这次调用。"
_UPDATING_AFTER_WRITE = "AI Team OS 正在更新，这次写入可能已经记下。几秒后先查一下，没有再重试。"


def _unfinished(root: Path) -> DesktopOperation | None:
    """A cut-off removal stays with the user. Reopening the app must not complete it."""
    try:
        change = state.pending(root)
    except (OSError, PackageError) as exc:
        logger.warning("Cannot read the program change record: %s", exc)
        return None
    return change if change and change.action != "uninstall" else None


def update_notice(*, written: bool = False) -> str:
    """What a tool call answers while this installation's service is being replaced, else nothing.
    *written*: the call was sent to change something, and only its answer is missing.

    The record alone is not enough. Nobody is about to bring the service back after a change
    was cut off, or after neither release started, and a pause the user chose outlives the update.
    """
    if provider.current().kind != "desktop":
        return ""
    root = layout.user_root()
    try:
        change = _unfinished(root)
        if not change or change.service.paused or not adapters.program_locked(root):
            return ""
        return _UPDATING_AFTER_WRITE if written else UPDATING
    except OSError as exc:
        logger.warning("Cannot tell whether the program is being updated: %s", exc)
        return ""


def launcher_environment(root: Path) -> dict[str, str]:
    """Enter through the selected launcher and the recorded data, whatever release this process runs."""
    from aiteam.session_env import scrub_session_env

    env = scrub_session_env()
    for key in ("AITEAM_DESKTOP_ROOT", "AITEAM_DESKTOP_VERSION_DIR", "AITEAM_BUILD_ID"):
        env.pop(key, None)
    return env | install.bound_environment(root)


def _repair(root: Path) -> subprocess.Popen[str]:
    """Run outside the connecting process: the host may end that one at any moment."""
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with stderr_path().open("ab") as log:
        return subprocess.Popen(
            [layout.executable(root, "aiteam-app"), "desktop", "repair", "--json"], env=launcher_environment(root),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, encoding="utf-8",
            creationflags=creationflags, start_new_session=os.name == "posix",
        )


def _refused(child: subprocess.Popen[str]) -> RuntimeStatus:
    try:
        answer = json.loads(child.communicate()[0])
        return failure(answer["reason"], f"上次的更新没有完成。{answer['message']}")
    except (ValueError, KeyError, TypeError):
        return failure("pending_operation", "上次的更新没有完成，请运行 aiteam-app desktop repair。")


def settle(db: Path, deadline: float) -> RuntimeStatus | None:
    """Wait for a running change, or finish one that nobody is working on.

    None means the service can be used the ordinary way, including a pause the user chose.
    Otherwise the reason the change is still open, for when the service cannot be reached.
    """
    root = layout.user_root()
    child = None
    while _unfinished(root) and same_database(install.database_path(root), db):
        if child and child.poll() is not None:
            refused = _refused(child)
            if refused.reason != "operation_busy":
                return refused if _unfinished(root) else None
            child = None  # Several sessions can open at once. Another one's repair came first.
        if time.monotonic() >= deadline:
            return failure("updating", UPDATING)
        if not child and not adapters.program_locked(root):
            child = _repair(root)
        time.sleep(0.1)
    return None
