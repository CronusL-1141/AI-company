"""An installed desktop program and one Codex home, for the Codex adapter's tests."""

from __future__ import annotations

import json
import os
import runpy
import shutil
from pathlib import Path

import api_stand_in
import pytest

from aiteam.desktop import layout
from aiteam.types import AdapterTarget

ROOT = Path(__file__).resolve().parents[3]
CALLS = "src/aiteam/mcp/codex_hooks.py"
MATERIALS = [
    "pyproject.toml",
    "scripts/codex_adapter.py",
    "scripts/codex_runtime.py",
    "src/aiteam/session_env.py",
    CALLS,
    "src/aiteam/mcp/http_headers.py",
    "src/aiteam/hooks/entry_stub.py",
    "src/aiteam/hooks/hook_core.py",
    "src/aiteam/hooks/hook_versions.py",
    "src/aiteam/hooks/http_hooks.py",
    "src/aiteam/hooks/managed_paths.py",
    "src/aiteam/services/codex_hook_readiness.py",
    "src/aiteam/services/codex_receipt.py",
    "src/aiteam/services/codex_release.py",
    "plugin/harness/codex",
]


def isolate(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
                 "AITEAM_DB_PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, str(folder / name.lower()))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)


def add_version(program: Path, name: str, tree: Path = ROOT) -> Path:
    """The version folder of a build made from ``tree``, which can be an earlier release."""
    version = program / "versions" / name
    add_materials(version, tree)
    return version


def add_materials(version: Path, tree: Path = ROOT) -> None:
    """Give ``version`` what the Codex adapter takes from a build, and its label for the hooks among it."""
    materials = version / "materials"
    for item in MATERIALS:
        source, destination = tree / item, materials / item
        if not source.exists():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(source, destination)
    # By the rules of that tree, as when it was built, and not by what this program knows of them.
    build_rules = runpy.run_path(str(tree / "scripts/codex_adapter.py"), run_name="_codex_adapter_of_the_build")
    release = build_rules["hook_release"](materials)
    path = version / "build.json"
    build = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    path.write_text(json.dumps({**build, "hook_releases": {"codex": release.name}}), encoding="utf-8")


def installed(folder: Path, monkeypatch: pytest.MonkeyPatch) -> AdapterTarget:
    """The selected version of a program made from this tree, about to connect one Codex home."""
    isolate(folder, monkeypatch)
    root, program = folder / "指定 配置", folder / "安装 程序"
    root.mkdir()
    version = add_version(program, "one")
    (program / "CURRENT").write_text("one\n", encoding="ascii")
    launcher = layout.executable(program, "aiteam-host")
    launcher.write_bytes(b"fixture launcher; do not execute\n")
    launcher.chmod(0o700)
    bind(program, Path(os.environ["AITEAM_DB_PATH"]))
    return AdapterTarget(host="codex", root=root, program_root=program, version_dir=version,
                         api_url=f"http://127.0.0.1:{api_stand_in.free_port()}", hooks_only=os.name == "nt")


def bind(program: Path, database: Path) -> None:
    """Record the database the program was installed for, whatever this process would use."""
    (program / "installation.json").write_text(json.dumps({
        "schema": 1, "initialized": False, "data_dir": str(database.parent), "database": str(database),
        "executable": str(layout.executable(program, "aiteam-host"))}), encoding="utf-8")


def apply(target: AdapterTarget, action: str, operation: str) -> list[str]:
    """Carry an operation through; returned is what each phase told the user."""
    from aiteam.desktop.codex_adapter import execute

    said = []
    for phase in ("prepare", "commit", "finish"):
        result = execute(target, action, phase, operation)
        assert result.ok, (phase, result.reason, result.message)
        said.append(result.message)
    return said


def hooks(target: AdapterTarget) -> dict:
    return json.loads((target.root / "hooks.json").read_text(encoding="utf-8"))
