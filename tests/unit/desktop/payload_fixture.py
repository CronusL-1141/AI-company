"""Disposable program layouts with platform-correct native headers. Never execute the fixtures."""

import json
import os
import struct
from pathlib import Path

from aiteam.desktop import layout, resources


def native_entry(path: Path, body: bytes, *, wrong_arch: bool = False) -> None:
    target = layout.native_target()
    arm = target.startswith("aarch64") != wrong_arch
    if target.endswith("-darwin"):
        header = struct.pack("<8I", 0xFEEDFACF, 0x0100000C if arm else 0x01000007, 0, 2, 0, 0, 0, 0)
    elif target.endswith("-windows-msvc"):
        pe_header = struct.pack("<4sHHIIIHHH", b"PE\0\0", 0xAA64 if arm else 0x8664, 0, 0, 0, 0, 2, 2, 0x20B)
        header = b"MZ" + bytes(58) + struct.pack("<I", 64) + pe_header
    else:
        header = b"\x7fELF\2\1\1" + bytes(9) + struct.pack("<HH", 3, 183 if arm else 62) + bytes(44)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + body)
    path.chmod(0o755)


def service_package(version: Path) -> Path:
    """Supply the files the real source selector requires, without running a test interpreter."""
    site = version / "python" / ("Lib" if os.name == "nt" else "lib/python3.12") / "site-packages"
    for name in ("__init__.py", "api/app.py", "runtime/serve.py", "storage/local_service.py"):
        path = site / "aiteam" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('__version__ = "1.19.0"\n')
    return site


def build_payload(root: Path, build: str) -> Path:
    version = root / "versions" / build
    native_entry(layout.interpreter(version), b"CPython")
    service_package(version)
    materials = version / "materials"
    materials.mkdir()
    (materials / "install.py").write_text("# Installer\n")
    dashboard = version / "dashboard"
    (dashboard / "assets").mkdir(parents=True)
    (dashboard / "index.html").write_text('<script src="/assets/index.js"></script>')
    (dashboard / "assets/index.js").write_text("console.log(1)")
    (version / "build.json").write_text(json.dumps({
        "schema": 1, "build_id": build, "target": layout.native_target(),
        "version": "1.2.3", "python_version": "3.12.11",
    }))
    (version / "resources.json").write_text(json.dumps(resources.inventory(version)))
    (root / "CURRENT").write_bytes(build.encode("ascii") + b"\n")
    for name in layout.ENTRIES:
        native_entry(layout.executable(root, name), f"{build} {name}".encode())
    return version
