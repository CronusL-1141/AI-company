"""Tiny program payloads for release tests. The entry files are never executed."""

import json
from pathlib import Path

from aiteam.desktop import layout, resources


def make_payload(root: Path, *, target: str, version: str, build_id: str) -> Path:
    build = root / "versions" / build_id
    windows = target.endswith("-windows-msvc")
    interpreter = "python.exe" if windows else "bin/python3.12"
    files = {
        root / "CURRENT": f"{build_id}\n".encode(),
        build / "build.json": json.dumps({
            "schema": 1, "version": version, "target": target, "build_id": build_id,
            "python_version": "3.12.12",
        }).encode(),
        build / "python" / interpreter: b"CPython\n",
        build / "dashboard/index.html": b"<html></html>\n",
        build / "materials/install.py": b"# Install\n",
    }
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    suffix = ".exe" if windows else ""
    for name in layout.ENTRIES:
        (root / (name + suffix)).write_bytes(name.encode())
    if not windows:
        for path in (build / "python" / interpreter, *(root / name for name in layout.ENTRIES)):
            path.chmod(0o755)
    (build / "resources.json").write_text(json.dumps(resources.inventory(build)), encoding="utf-8")
    return root
