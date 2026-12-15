"""Build a hidden macOS WebKit observer in a clean, short-lived directory."""

import subprocess
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "desktop/probes/window/task_wall.swift"


def sandbox_environment(directory):
    env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
    for key in (
        "HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
        "CLAUDE_CONFIG_DIR", "CODEX_HOME",
    ):
        value = directory / key
        value.mkdir()
        env[key] = str(value)
    env["CFFIXED_USER_HOME"] = env["HOME"]
    env["AITEAM_DB_PATH"] = str(directory / "AITEAM_DATA_DIR" / "probe.db")
    return env


def compile_probe(directory: Path) -> Path:
    cache = directory / "module-cache"
    binary = directory / "task-wall"
    subprocess.run(
        ["/usr/bin/swiftc", "-module-cache-path", str(cache), "-framework", "AppKit",
         "-framework", "WebKit", str(SOURCE), "-o", str(binary)],
        check=True,
        timeout=90,
        env=sandbox_environment(directory),
    )
    return binary
