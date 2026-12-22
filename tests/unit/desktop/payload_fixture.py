"""Disposable program layouts with platform-correct native headers. Never execute the fixtures."""

import json
import os
import struct
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError, URLError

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


def build_payload(root: Path, build: str, release: str = "1.2.3") -> Path:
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
        "version": release, "python_version": "3.12.11",
    }))
    (version / "resources.json").write_text(json.dumps(resources.inventory(version)))
    (root / "CURRENT").write_bytes(build.encode("ascii") + b"\n")
    for name in layout.ENTRIES:
        native_entry(layout.executable(root, name), f"{build} {name}".encode())
    return version


class SelfChecks:
    """Answer the startup check for fixture interpreters, which cannot run.

    Only the child process is replaced. The real preflight starts it and judges its answer,
    and the real reader compares the database with the structure each release knows.
    """

    def __init__(self, monkeypatch):
        from aiteam.runtime import restart
        from aiteam.storage.schema_generation import READABLE_GENERATION

        self.checked = []
        self.broken = {}
        self.known = {}  # Build -> the highest database structure it reads, where not this code's.
        self.contracts = {}
        self._newest = READABLE_GENERATION
        monkeypatch.setattr(restart, "subprocess", SimpleNamespace(**vars(subprocess) | {"run": self._run}))

    def _run(self, command, *, env, check, timeout, **_options):
        from aiteam.api.contract import CONTRACT_WINDOW
        from aiteam.storage import schema_generation

        assert check and timeout > 0
        code, build = Path(env["PYTHONPATH"]), env["AITEAM_BUILD_ID"]
        self.checked.append(build)
        known = self.known.get(build, self._newest)
        error = self.broken.get(build, "")
        try:
            with mock.patch.object(schema_generation, "READABLE_GENERATION", known):
                schema_generation.refuse_newer(Path(command[-1]))
        except schema_generation.SchemaTooNew as exc:
            error = f"aiteam.storage.schema_generation.SchemaTooNew: {exc}"
        if error:
            raise subprocess.CalledProcessError(1, command, stderr=f"Traceback (most recent call last):\n{error}")
        return subprocess.CompletedProcess(command, 0, stderr="", stdout=json.dumps({
            "source_file": str((code / "aiteam/api/app.py").resolve()),
            "launcher_file": str((code / "aiteam/runtime/serve.py").resolve()),
            "version": "1.19.0", "schema_generation": schema_generation.SCHEMA_GENERATION,
            "contract": self.contracts.get(build, CONTRACT_WINDOW.model_dump()),
        }))


class HealthAnswers:
    """Answer the health route for a service that exists only as a status, as the route itself would."""

    def __init__(self, monkeypatch, service):
        from aiteam.runtime import readiness

        self.without_pages = set()
        self.unreadable = set()
        self._service = service
        monkeypatch.setattr(readiness, "open_api", self._open)

    def _open(self, url, timeout):
        from aiteam.api.contract import CONTRACT_WINDOW
        from aiteam.types import HealthAnswer

        assert timeout > 0
        live = self._service()
        if not live or live.state != "running":
            raise URLError(ConnectionRefusedError())
        assert url == f"{live.url}/api/health?task_count=1"
        if live.build_id in self.unreadable:
            raise HTTPError(url, 500, "Internal Server Error", {}, BytesIO(b"{}"))
        return BytesIO(HealthAnswer(
            status="ok", version="1.19.0", data_dir=str(Path(live.db_path).parent), data_dir_mode="env",
            cc_config_dir="", schema_generation=1, contract=CONTRACT_WINDOW, pid=live.pid, db_path=live.db_path,
            manager=live.manager, provider=live.provider.model_dump(exclude={"launcher"}), build_id=live.build_id,
            dashboard=live.build_id not in self.without_pages, task_count=1,
        ).model_dump_json().encode())
