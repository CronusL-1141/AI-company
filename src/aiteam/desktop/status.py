"""Read-only desktop status. Installed files, observed sessions and live builds are distinct."""

from __future__ import annotations

import os
import shutil
import tomllib
from pathlib import Path

from aiteam import __version__, paths, runtime
from aiteam.cli.commands import paths_cmd
from aiteam.cli.manager import run_async
from aiteam.database_path import default_db_path
from aiteam.desktop import install, layout
from aiteam.desktop.layout import PackageError
from aiteam.storage.host_observations import history
from aiteam.types import RuntimeStatus


def _program(root: Path, problems: list[str]) -> dict:
    command = shutil.which("aiteam")
    alias = layout.executable(root, "aiteam-app")
    program = {"root": str(root), "cli": command, "alias": str(alias), "cli_version": __version__,
               "installed": root.is_dir(), "build_id": "", "dashboard": False}
    if not program["installed"]:
        problems.append("not_installed")
        return program
    try:
        version = layout.selected_version(root)
        program.update(build_id=version.name, dashboard=layout.dashboard_ready(version / "dashboard"))
        build = layout.check_version(version)
        program.update(version=build["version"], python=str(layout.interpreter(version)))
        if not all(layout.executable(root, name).is_file() for name in layout.ENTRIES):
            problems.append("missing_launcher")
        program["application"] = str(install.shell_path(root))
    except PackageError as exc:
        problems.append(exc.reason)
    return program


def _codex_registered(root: Path) -> bool | None:
    try:
        settings = tomllib.loads((root / "config.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    entries = settings.get("mcp_servers", {})
    return isinstance(entries, dict) and isinstance(entries.get("ai-team-os"), dict)


def _hosts(db: Path | None) -> dict:
    configured = paths_cmd.report()
    cc, codex = configured["claude"], configured["codex"]
    cc_root, codex_root = Path(cc["config_dir"]), Path(codex["home"])
    evidence = {"cc": None, "codex": None}
    if db is not None:
        evidence = run_async(history(db, cc=cc_root, codex=codex_root))
    return {
        "cc": {"root": str(cc_root), "observed": evidence["cc"],
               "configured": bool(cc["main_chain_registered"] or cc["mcp_registered"] or cc["plugin"]["enabled"]),
               "mcp": cc["mcp_registered"], "hook": cc["main_chain_registered"]},
        "codex": {"root": str(codex_root), "observed": evidence["codex"],
                  "configured": _codex_registered(codex_root), "receipt": codex["receipt_exists"]},
    }


def report() -> dict:
    problems: list[str] = []
    root = layout.user_root()
    program = _program(root, problems)
    db = None
    data_dir = ""
    try:
        if root.is_dir() and paths.resolve_data_dir().mode != "env" and not os.environ.get("AITEAM_DB_PATH"):
            chosen = install.bound_environment(root)
            data_dir = chosen[paths.DATA_DIR_ENV]
            db = Path(chosen["AITEAM_DB_PATH"])
        else:
            data_dir = str(paths.os_data_dir())
            db = default_db_path().resolve()
        status = runtime.inspect(db_path=db, url=os.environ.get("AITEAM_API_URL", ""))
    except (PackageError, OSError) as exc:
        status = RuntimeStatus(ok=False, state="unavailable", reason=getattr(exc, "reason", "missing_data_dir"),
                               message=str(exc))
    if not status.ok:
        problems.append(status.reason)
    return {"program": program, "data_dir": data_dir, "service": status.model_dump(),
            "hosts": _hosts(db), "problems": list(dict.fromkeys(problems))}
