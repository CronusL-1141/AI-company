"""Hand an HTTP MCP restart to a detached process for one attempt."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import psutil

from aiteam.paths import DataDirMissing
from aiteam.runtime import process, provider, registry

logger = logging.getLogger(__name__)


def _start_control_process(db: Path, parameters: list[str]) -> None:
    target = provider.current()
    command = [target.python, "-m", "aiteam.runtime.restart_worker", *parameters]
    env = process.child_env(db, provider=target)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    with process.stderr_path().open("ab") as log_file:
        subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log_file,
            env=env, cwd=process.working_directory(target), close_fds=True,
            creationflags=creationflags, start_new_session=os.name == "posix",
        )


def start_background_restart(url: str, *, force: bool, source_root: str) -> dict[str, Any]:
    """Give the worker the exact database, address and originating API identity."""
    if os.environ.get("AITEAM_API_URL"):
        return {"success": False, "error": "manual_api_url", "detail": "已设置固定 API 连接地址，无法启停服务。"}
    try:
        _, port = registry.local_address(url)
        if not port:
            return {"success": False, "error": "invalid_address", "detail": "无法确定本机服务的原地址。"}
        db = registry.selected_db()
        current = psutil.Process(os.getpid())
        created_at = current.create_time()
    except (psutil.Error, OSError, registry.RuntimeConflict) as exc:
        logger.warning("Could not identify the original API for restart: %s", exc)
        reason = "missing_data_dir" if isinstance(exc, DataDirMissing) else "ownership_unverified"
        return {"success": False, "error": reason, "detail": str(exc)}

    args = [url, str(db), str(current.pid), str(created_at)]
    if force:
        args.append("--force")
    if source_root:
        args.append(f"--source-root={source_root}")
    try:
        _start_control_process(db, args)
    except (OSError, registry.RuntimeConflict) as exc:
        logger.warning("Could not hand off API restart: %s", exc)
        return {"success": False, "error": "spawn_failed", "detail": str(exc)}
    return {
        "success": True, "status": "started", "old_pid": current.pid, "api_url": url,
        "message": "已交接本机重启。运行 aiteam service status 查看实际结果。",
    }


def main(argv: list[str] | None = None) -> int:
    from aiteam.runtime import apply

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("database", type=Path)
    parser.add_argument("expected_pid", type=int)
    parser.add_argument("expected_created_at", type=float)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--source-root", default="")
    options = parser.parse_args(argv)
    result = apply(
        "restart", url=options.url, db_path=options.database, expected_pid=options.expected_pid,
        expected_created_at=options.expected_created_at,
        force=options.force, source_root=options.source_root,
    )
    if result.ok:
        return 0
    logger.error("HTTP MCP restart failed (%s): %s", result.reason, result.message)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
