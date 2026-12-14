#!/usr/bin/env python3
"""I43: a second API process of a database writes nothing to it.

An API process takes its database's service lock as the first step of its startup,
before anything opens the database, and exits when another process holds it
(aiteam.storage.local_service; design docs/shared-local-service-design.md 4.3). A
start that wrote first (an import, create_app, a lifespan step moved ahead of the
lock) would bring back what the lock exists for: an API that loses the port still
migrating and rewriting the database of the one serving it.

The check builds a database in a temporary home, holds its service lock the way the
serving process does, and starts the real API on it the way a hand-started or
launchd-kept one starts (``python -m uvicorn aiteam.api.app:create_app --factory``).
That process must exit by itself, say the database is served, and leave the database
as it was: its file and WAL byte for byte, no auxiliary file created or removed
(scripts/sqlite_file_state.py; a read-only open that creates the -wal and -shm it does
not find is caught too).

Usage: python3 scripts/check_service_lock.py
Exit: 0 = held, 1 = the second process wrote, kept running, or did not say why it stopped.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_TIMEOUT_S = 120
# A refused start takes a few seconds (interpreter, imports, the lock's patience); one
# still running after this long is serving.
_REFUSAL_S = 60
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from sqlite_file_state import file_state  # noqa: E402 - after the path

from aiteam.paths import DB_NAME  # noqa: E402 - after the path
from aiteam.session_env import scrub_session_env  # noqa: E402 - standard library only, after the path


def _environment(home: Path, data: Path) -> dict[str, str]:
    """A machine of its own: nothing of the caller's data, config or session."""
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    return {"HOME": str(home), "AITEAM_DATA_DIR": str(data), "TMPDIR": str(home / "tmp"),
            "PATH": os.environ.get("PATH", os.defpath), "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "NO_PROXY": "*",
            "FASTMCP_CHECK_FOR_UPDATES": "off"}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _run_second_api(env: dict[str, str], workdir: Path) -> tuple[int | None, str]:
    """(exit code, stderr) of the real API started on the held database; None when it
    was still running after _REFUSAL_S and had to be stopped."""
    log = workdir / "second-api.log"
    with log.open("wb") as stderr:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(_free_port())],
            cwd=workdir, env=scrub_session_env(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=stderr)
        try:
            code = process.wait(_REFUSAL_S)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(10)
    return code, log.read_text(encoding="utf-8", errors="replace")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="i43-") as workdir:
        home, data = Path(workdir) / "home", Path(workdir) / "data"
        database = data / DB_NAME
        data.mkdir()
        env = _environment(home, data)
        built = subprocess.run(
            [sys.executable, "-c", "import asyncio\nfrom aiteam.storage.connection import close_db, init_db\n"
             "async def main():\n    await init_db()\n    await close_db()\nasyncio.run(main())\n"],
            env=env, capture_output=True, text=True, timeout=_TIMEOUT_S)
        if built.returncode != 0:
            print(f"❌ 建库失败：{built.stderr.strip()[-800:]}")
            return 1
        # Importing the storage layer must not reach the caller's database.
        os.environ["AITEAM_DB_PATH"] = str(database)
        from aiteam.storage.local_service import hold_service_lock

        with hold_service_lock(database):
            before = file_state(database)
            began = time.monotonic()
            code, stderr = _run_second_api(env, Path(workdir))
            took = time.monotonic() - began
            after = file_state(database)
    problems = []
    if code is None:
        problems.append(f"第二个 API {_REFUSAL_S} 秒后仍在运行（已停止它），没有因库已有服务而退出")
    elif code == 0:
        problems.append("第二个 API 正常退出（退出码 0），没有因库已有服务而拒绝启动")
    if "已有本机服务在运行" not in stderr:
        problems.append("第二个 API 的输出里没有说明库已有服务：\n" + stderr.strip()[-800:])
    if after != before:
        changed = {name: (before[name], after[name]) for name in before if before[name] != after[name]}
        problems.append(f"第二个 API 改动了库文件（文件：改前 → 改后，None 为不存在）：{changed}")
    if problems:
        print("\n".join(f"❌ {problem}" for problem in problems))
        return 1
    print(f"同库第二个 API {took:.1f} 秒内退出（退出码 {code}），库文件与 WAL 逐字节未变，没有新增辅助文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
