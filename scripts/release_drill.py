#!/usr/bin/env python3
"""Upgrade drill: the candidate's API started on a copy of the real database, timed to healthy.

    python3 scripts/release_drill.py --data-dir <real data folder> --work <throwaway folder> \\
        [--limit 300] [--expect-version X.Y.Z] [--expect-generation N] [--json OUT]

Run from the candidate's checkout (its ``src`` is what starts). A migration that is quick
on a test database can take minutes on a user's years-old one, and the service manager
then judges the first start after an upgrade a failure. Only the database is copied, into
``<work>/data``: the file first, then its write-ahead log, again if the log restarted in
between (a checkpoint only moves log frames into the file, so a later log holds every frame
the earlier file copy has). The copy is a copy-on-write clone where the file system allows.

The API runs under the macOS kernel sandbox: writes only below ``--work``, no outbound
connection except to itself, no other program, no Apple events, and no session file of either
host (``.jsonl``): the calls a start fills in from those are new records, and would hide a
migration that adds rows. Its home and data folder point into ``--work`` (inherited folder
overrides and the launching session's variables are dropped, so the host folders follow that
home). Reported: seconds to a healthy answer (over ``--limit`` is a failure, the way a
service manager would see it), the version and schema generation it reports, and the row
counts of the main tables before and after. The copy is removed at the end. macOS only
(ruling 2 of the release process design).

Exit: 0 healthy in time and as expected, 1 not, 2 usage error or nothing to copy.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIMIT = 300
ROW_TABLES = ("projects", "teams", "agents", "tasks", "task_memos", "memories", "reports")
DATABASE = "aiteam.db"



def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


core = _load("_drill_hook_core", "src/aiteam/hooks/hook_core.py")  # the candidate's address and API opener
session_env = _load("_drill_session_env", "src/aiteam/session_env.py")  # the candidate's session scrubber
free_port = _load("_drill_lifecycle", "scripts/check_install_lifecycle.py").free_port  # never port 8000


def wal_salt(path: Path) -> bytes:
    """The salts in a SQLite write-ahead log header; they change when the log restarts."""
    try:
        with path.open("rb") as handle:
            return handle.read(32)[16:24]
    except FileNotFoundError:
        return b""


def clone_database(source: Path, target: Path, attempts: int = 5) -> None:
    """A consistent copy of a live WAL database (the file, then its log; again if the log restarted)."""
    log = source.with_name(source.name + "-wal")
    for _ in range(attempts):
        salt = wal_salt(log)
        for original in (source, log):
            copy = target.with_name(original.name)
            copy.unlink(missing_ok=True)
            if original.is_file():
                subprocess.run(["cp", "-c", str(original), str(copy)], check=True)
        if wal_salt(target.with_name(log.name)) == salt:
            return
    raise RuntimeError(f"the log kept restarting: no consistent copy in {attempts} attempts")


def row_counts(db: Path) -> dict[str, int]:
    connection = sqlite3.connect(db)
    try:
        tables = {row[0] for row in connection.execute("select name from sqlite_master where type='table'")}
        return {t: connection.execute(f'select count(*) from "{t}"').fetchone()[0] for t in ROW_TABLES if t in tables}
    finally:
        connection.close()


def profile(work: Path, port: int) -> str:
    """Writes only below ``work``; outbound only to the API itself; no session file, other program or Apple event."""
    python = Path(sys.base_prefix).resolve()
    return (f'(version 1)(allow default)(deny file-write* (subpath "/"))'
            f'(allow file-write* (subpath "{work}") (subpath "/dev"))'
            r'(deny file-read-data (regex #"\.jsonl$"))'
            f'(deny network-outbound (remote ip "*:*"))(allow network-outbound (remote ip "localhost:{port}"))'
            f'(deny process-exec*)(allow process-exec* (subpath "{python}"))(deny appleevent-send)')


def start(work: Path, limit: int, log: Path) -> tuple[float, dict | None]:
    """Seconds from start to a healthy answer, and that answer (None when none came within ``limit``)."""
    port = free_port()
    isolated = {"HOME": work / "home", "TMPDIR": work / "tmp", "AITEAM_DATA_DIR": work / "data"}
    for folder in isolated.values():
        folder.mkdir(parents=True, exist_ok=True)
    # Host folders follow HOME once the inherited overrides are gone; no proxy: the sandbox allows no network.
    inherited = {k: v for k, v in os.environ.items()
                 if "proxy" not in k.lower() and not k.startswith(("AITEAM_", "CLAUDE_", "CODEX_"))}
    env = session_env.scrub_session_env({**inherited, **{k: str(v) for k, v in isolated.items()},
                                         "AITEAM_API_URL": core.api_url_for(port), "PYTHONPATH": str(ROOT / "src"),
                                         "PYTHONDONTWRITEBYTECODE": "1"})
    argv = ["sandbox-exec", "-p", profile(work, port), str(Path(sys.executable).resolve()), "-m", "uvicorn",
            "aiteam.api.app:create_app", "--factory", "--host", "127.0.0.1", "--port", str(port)]
    started, health = time.monotonic(), None
    with log.open("ab") as output:
        api = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                               start_new_session=True)
        try:
            while health is None and time.monotonic() - started < limit and api.poll() is None:
                try:
                    with core.open_api(f"{core.api_url_for(port)}/api/health", timeout=2) as answer:
                        health = json.loads(answer.read())
                except OSError:
                    time.sleep(1)
        finally:
            seconds = time.monotonic() - started
            os.killpg(api.pid, signal.SIGTERM)
            try:
                api.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(api.pid, signal.SIGKILL)
                api.wait()
    return seconds, health


def drill(data_dir: Path, work: Path, limit: int, expect_version: str | None, expect_generation: int | None) -> dict:
    source = data_dir / DATABASE
    if not source.is_file():
        raise FileNotFoundError(f"no database at {source}")
    (work / "data").mkdir(parents=True, exist_ok=True)
    db = work / "data" / DATABASE
    try:
        clone_database(source, db)
        before = row_counts(db)
        seconds, health = start(work, limit, work / "api.log")
        after = row_counts(db)
    finally:
        shutil.rmtree(work / "data", ignore_errors=True)
    health = health or {}
    problems = []
    if not health:
        problems.append(f"no healthy answer within {limit}s: a service manager would judge the start failed"
                        if seconds >= limit else "the API stopped before it answered (see api.log)")
    if health and expect_version and health.get("version") != expect_version:
        problems.append(f"version {health.get('version')}, expected {expect_version}")
    if health and expect_generation is not None and health.get("schema_generation") != expect_generation:
        problems.append(f"schema generation {health.get('schema_generation')}, expected {expect_generation}")
    problems += [f"rows in {t}: {before[t]} before, {after.get(t)} after" for t in before if after.get(t) != before[t]]
    return {"database_gb": round(source.stat().st_size / 1e9, 2), "seconds": round(seconds, 1), "limit": limit,
            "version": health.get("version"), "schema_generation": health.get("schema_generation"),
            "rows": before, "log": str(work / "api.log"), "problems": problems}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", type=Path, required=True, help="the data folder whose database is copied")
    parser.add_argument("--work", type=Path, required=True, help="throwaway folder for the copy and the API")
    parser.add_argument("--limit", type=int, default=LIMIT, help=f"seconds to healthy (default {LIMIT})")
    parser.add_argument("--expect-version", help="the version the API must report")
    parser.add_argument("--expect-generation", type=int, help="the schema generation the API must report")
    parser.add_argument("--json", type=Path, help="write the result here")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("the upgrade drill runs on macOS only")
    try:
        result = drill(args.data_dir, args.work.resolve(), args.limit, args.expect_version, args.expect_generation)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"✗ {exc}")
        return 2
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    answered = "healthy after" if result["version"] else "no healthy answer after"
    print(f"database {result['database_gb']} GB, {answered} {result['seconds']}s (limit {args.limit}s), "
          f"version {result['version']}, schema generation {result['schema_generation']}")
    print("\n".join(f"✗ {problem}" for problem in result["problems"]) or "✓ rows of the main tables unchanged")
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
