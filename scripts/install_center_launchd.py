#!/usr/bin/env python3
"""Manage the LaunchAgent that keeps a multi-host sync center's API running.

The job uses a fixed loopback port. The default is to preview the configuration;
--apply installs or migrates the job and --remove --apply unloads it.

Usage: python3 scripts/install_center_launchd.py [--apply] [--remove] [--port PORT]
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shlex
import sys
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aiteam.paths import API_HOST, DATA_DIR_ENV, DataDirMissing, os_data_dir  # noqa: E402
from aiteam.runtime import center  # noqa: E402
from aiteam.session_env import scrub_session_env  # noqa: E402

LABEL = center.LABEL
SCHEDULING_KEYS = center.SCHEDULING_KEYS
TEMPLATE = ROOT / "scripts" / "launchd" / "center-api.plist.template"
LOG_NAME = "center-api.launchd.log"


def render(
    *, python: str, repo: Path, port: int, log: Path, path: str, label: str = LABEL,
    data_dir: Path | None = None, db_path: Path | None = None,
) -> str:
    """Render the foreground command with launchd's explicit environment."""
    environment = {"PATH": path, "PYTHONPATH": str(repo / "src"), center.MANAGER_ENV: "center"}
    if data_dir is not None:
        environment[DATA_DIR_ENV] = str(data_dir)
    if db_path is not None:
        environment["AITEAM_DB_PATH"] = str(db_path)
    variables = "\n".join(f"        <key>{key}</key>\n        <string>{escape(value)}</string>"
                          for key, value in environment.items())
    text = TEMPLATE.read_text(encoding="utf-8")
    return text.format(label=escape(label), python=escape(python), repo=escape(str(repo)),
                       port=port, log=escape(str(log)), environment=variables)


def _draft(
    db: Path, target: Path, label: str, port: int, previous: center.Registration | None,
) -> center.Registration:
    if previous is None:
        data_dir = os_data_dir().resolve() if os.environ.get(DATA_DIR_ENV, "").strip() else None
        content = render(python=sys.executable, repo=ROOT, port=port, log=db.parent / LOG_NAME,
                         path=os.environ.get("PATH", ""), label=label, data_dir=data_dir, db_path=db).encode()
    else:
        values = dict(previous.values)
        values["ProgramArguments"] = [
            previous.args[0], "-m", "aiteam.runtime.serve", "--host", API_HOST, "--port", str(port),
        ]
        env = scrub_session_env(previous.environment)
        env.pop("AITEAM_API_URL", None)
        env.pop("AITEAM_RUNTIME_URL", None)
        env.pop("WEB_CONCURRENCY", None)
        env.update({"AITEAM_DB_PATH": str(db), center.MANAGER_ENV: "center"})
        values["EnvironmentVariables"] = env
        content = plistlib.dumps(values, sort_keys=False)
    return center.Registration.parse(target, content, label)


def center_refusal(db_path: Path) -> str:
    try:
        center.expected_node_id(db_path)
    except center.CenterError as exc:
        return str(exc)
    return ""


def _preview(target: Path, label: str, uid: int, db: Path, port: int | None, *, remove: bool) -> None:
    previous = center.read_registration(target, label)
    if previous and not center.same_database(previous.database(), db):
        raise center.CenterError(f"{target} 属于数据库 {previous.database()}，当前选择的是 {db}。")
    domain = f"gui/{uid}"
    if remove:
        print(shlex.join(["launchctl", "bootout", f"{domain}/{label}"]))
        print(shlex.join(["rm", str(target)]))
    else:
        center.expected_node_id(db)
        selected_port = port or (previous.checked_port() if previous else center.first_port(db))
        draft = _draft(db, target, label, selected_port, previous)
        print(f"# {target}\n{draft.content.decode()}")
        if previous is not None:
            print("# 已加载的同一作业换配置时才会先卸载。")
            print(shlex.join(["launchctl", "bootout", f"{domain}/{label}"]))
        print(shlex.join(["launchctl", "bootstrap", domain, str(target)]))
    print("（预演：加 --apply 执行上述操作）")


def main(argv: list[str] | None = None, *, label: str = LABEL, target: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    if args.port is not None and not 0 < args.port < 65536:
        parser.error("--port 必须在 1 到 65535 之间")
    if sys.platform != "darwin":
        print("launchd 只在 macOS 上。")
        return 2
    target = target or center.plist_path(Path.home(), label)
    uid = os.getuid()
    from aiteam.storage.connection import default_db_path

    try:
        db = default_db_path().expanduser().resolve()
        if args.apply:
            from aiteam.runtime.lifecycle import update_center

            print(update_center(db, target, label, uid, args.port, remove=args.remove, draft=_draft))
        else:
            _preview(target, label, uid, db, args.port, remove=args.remove)
    except (center.CenterError, DataDirMissing, OSError) as exc:
        print(f"中心作业操作失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
