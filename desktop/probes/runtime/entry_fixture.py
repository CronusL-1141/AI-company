"""Offline subprocess fixture. Never starts a service, host, or model client."""

import json
import sqlite3
import ssl
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import aiteam
from aiteam.paths import os_data_dir

CHILD_IDENTITY = """
import json, site, sys
from pathlib import Path
import aiteam
print(json.dumps({
    "python": str(Path(sys.executable).resolve()),
    "aiteam": str(Path(aiteam.__file__).resolve()),
    "cwd": str(Path.cwd().resolve()),
    "user_site_enabled": site.ENABLE_USER_SITE,
}))
"""


def main(entry: str, hook_support: dict[str, str] | None = None) -> None:
    stdin = sys.stdin.read()
    # Exercise native SQLite and reopen the file across a persistence boundary.
    with closing(sqlite3.connect("probe.sqlite")) as writer, writer:
        writer.execute("CREATE TABLE observations (payload TEXT)")
        writer.execute("INSERT INTO observations VALUES (?)", (stdin,))
    with closing(sqlite3.connect("probe.sqlite")) as reader:
        (stored,) = reader.execute("SELECT payload FROM observations").fetchone()

    child_identity = subprocess.check_output(
        [sys.executable, "-c", CHILD_IDENTITY], encoding="utf-8", timeout=10,
    )
    observation = {
        "entry": entry,
        "python": str(Path(sys.executable).resolve()),
        "prefix": str(Path(sys.prefix).resolve()),
        "base_prefix": str(Path(sys.base_prefix).resolve()),
        "version": sys.version.split()[0],
        "aiteam": str(Path(aiteam.__file__).resolve()),
        "data_dir": str(os_data_dir().resolve()),
        "cwd": str(Path.cwd().resolve()),
        "argv": sys.argv[1:],
        "stdin": stored,
        "openssl": ssl.OPENSSL_VERSION,
        "child": json.loads(child_identity),
        "hook_script": str(Path(sys.argv[0]).resolve()) if hook_support else None,
        "hook_support": hook_support,
    }
    print(json.dumps(observation, ensure_ascii=False))
    print("stderr 输出", file=sys.stderr)
    raise SystemExit(23)


if __name__ == "__main__":
    entry = sys.argv.pop(1)
    main(entry)
