"""Resolve the interpreter that owns an explicit desktop source choice, never from a project on PATH."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from aiteam.desktop import layout
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider
from aiteam.types import DesktopSelection, RuntimeProvider


def source(version: Path, checkout: Path | None, python: Path | None) -> DesktopSelection:
    from aiteam.desktop.claude_chain import verify_source

    if not checkout or not checkout.is_absolute() or not checkout.is_dir():
        raise PackageError("source_unavailable", "请用 --root 指定已经安装的源码检出目录。")
    checkout = checkout.resolve()
    if not (checkout / "src/aiteam/runtime/__init__.py").is_file():
        raise PackageError("source_unavailable", "这份源码不支持共享服务切换，请先更新源码版。")
    if not python:
        # The release interpreter cannot take ownership of a source installation.
        executable = (sys.executable if not layout.running_version()
                      else shutil.which("python3") or shutil.which("python"))
        python = Path(executable) if executable else None
    if not python or not python.is_absolute() or python.resolve().is_relative_to(version.parents[1]):
        raise PackageError("source_unavailable", "请用 --python 指定原源码安装所用的系统 Python 绝对路径。")
    verify_source(version / "materials", checkout, python)
    return DesktopSelection(build_id=version.name, source_root=checkout, source_python=python)


def package(version: Path) -> RuntimeProvider:
    """Derive the exact identity the selected version will report in health."""
    selected = RuntimeProvider(kind="desktop", code_root=str(layout.code_root(version)),
                               python=str(layout.interpreter(version)))
    provider.validate(selected)
    return selected


def target(root: Path, choice: DesktopSelection) -> RuntimeProvider:
    """Verify a requested switch before touching the current service."""
    if not choice.source_root:
        return package(root.resolve() / "versions" / choice.build_id)
    selected = RuntimeProvider(kind="source", code_root=str(choice.source_root / "src"),
                               python=str(choice.source_python))
    provider.validate(selected)
    return selected


def owns(root: Path, source: RuntimeProvider | None) -> bool:
    """The same display label or build number can also occur in a different installation."""
    return bool(source and provider.same(source, package(layout.selected_version(root))))
