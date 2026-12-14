"""Resolve the installation that supplies the launcher for a local database."""

from __future__ import annotations

import logging
import os
import sys
import tomllib
from pathlib import Path

import aiteam
from aiteam.services import managed_paths
from aiteam.types import RuntimeProvider

LAUNCHER = "aiteam.runtime.serve"
_logger = logging.getLogger(__name__)


def current() -> RuntimeProvider:
    """Identify this process by the package it imported and its Python executable."""
    code = Path(aiteam.__file__).resolve().parents[1]
    python = Path(sys.executable).absolute()
    kind = "source" if code.name == "src" else "package"
    provider = RuntimeProvider(kind=kind, code_root=str(code), python=str(python))
    return provider.model_copy(update={"kind": "desktop"}) if desktop_version(provider) else provider


def desktop_version(provider: RuntimeProvider) -> Path | None:
    """Return the bundled Python's build directory when it contains the imported code."""
    code = Path(provider.code_root).resolve()
    for path in Path(provider.python).resolve().parents:
        if path.name == "python" and path.parent.parent.name == "versions":
            version = path.parent
            if code.is_relative_to(version) and (version / "build.json").is_file():
                return version
    return None


def _interpreter_identity(executable: str) -> tuple[Path, Path | None]:
    python = Path(executable)
    # A Python environment can give a symlink its own prefix and site configuration.
    for directory in (python.parent, python.parent.parent):
        if (directory / "pyvenv.cfg").is_file():
            return python.resolve(), directory.resolve()
    return python.resolve(), None


def same(a: RuntimeProvider | None, b: RuntimeProvider | None) -> bool:
    """Compare interpreter and imported code, independent of the display label."""
    try:
        return bool(
            a and b and all(Path(path).is_absolute() for path in (a.code_root, a.python, b.code_root, b.python))
            and Path(a.code_root).resolve() == Path(b.code_root).resolve()
            and _interpreter_identity(a.python) == _interpreter_identity(b.python)
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _removed(provider: RuntimeProvider) -> bool:
    """A broken interpreter, partial update or disconnected volume retains its selection."""
    code = Path(provider.code_root)
    if not code.is_absolute() or not Path(provider.python).is_absolute():
        return False
    root = Path(code.anchor)
    # A removable macOS volume has its own mount point, like a Windows drive.
    if sys.platform == "darwin" and code.is_relative_to("/Volumes"):
        root = Path(*code.parts[:3])
    return root.is_dir() and managed_paths.inspect(root, code / "aiteam", limit=0).kind == "absent"


def validate(provider: RuntimeProvider) -> None:
    """Require the registered interpreter and the supported launcher on disk."""
    from aiteam.runtime.registry import RuntimeConflict

    code = Path(provider.code_root)
    python = Path(provider.python)
    package = code / "aiteam"
    if not (
        code.is_absolute() and python.is_absolute() and python.is_file() and os.access(python, os.X_OK)
        and provider.launcher == LAUNCHER and (package / "__init__.py").is_file()
        and (package / "api" / "app.py").is_file() and (package / "runtime" / "serve.py").is_file()
    ):
        raise RuntimeConflict(
            "source_unavailable",
            f"安装 {code} 无法用 {python} 启动本机服务。请更新或修复该安装，或显式切换启动来源。",
        )


def select(db: Path, source_root: str = "", *, fallback: RuntimeProvider | None = None) -> RuntimeProvider:
    """Choose the explicit checkout, the registered provider, or this installation."""
    from aiteam.runtime import registry

    record = registry.load(db)
    registered = record.provider if record else None
    caller = fallback or current()
    if source_root:
        checkout = Path(source_root).expanduser().resolve()
        try:
            with (checkout / "pyproject.toml").open("rb") as manifest:
                if tomllib.load(manifest).get("project", {}).get("name") != "ai-team-os":
                    raise ValueError("项目名应为 ai-team-os")
        except (OSError, ValueError) as exc:
            raise registry.RuntimeConflict("source_unavailable", f"无法使用源码目录 {checkout}（{exc}）。") from exc
        code = checkout / "src"
        python = caller.python
        if registered and Path(registered.code_root).resolve() == code and not _removed(registered):
            python = registered.python
        selected = RuntimeProvider(kind="source", code_root=str(code), python=python)
    elif registered and not _removed(registered):
        selected = registered
    else:
        selected = caller
    validate(selected)
    if registered and not source_root and selected is caller:
        _logger.warning("原来提供本机服务的安装（%s）已不存在，将尝试由 %s（%s）启动。",
                        registered.code_root, selected.code_root, aiteam.__version__)
    return selected
