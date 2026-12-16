"""Keep deferred imports in a running service on the code it started with."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from importlib.util import spec_from_file_location
from pathlib import Path
from types import CodeType, ModuleType
from typing import Literal

_ROOT = Path(__file__).resolve().parents[1]
_Process = Literal["api", "stdio"]


def _stamp(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _Source(SourceFileLoader):
    """Compile the captured bytes on first import, without consulting a replacement .pyc."""

    def __init__(self, name: str, path: Path):
        super().__init__(name, str(path))
        self.stamp = _stamp(path)
        body = path.read_bytes()
        self.digest = hashlib.sha256(body).digest()
        # Imported modules already have executable code in sys.modules.
        self.body = None if name in sys.modules else body

    def changed(self, path: Path) -> bool:
        if _stamp(path) == self.stamp:
            return False
        return hashlib.sha256(path.read_bytes()).digest() != self.digest

    def get_code(self, fullname: str) -> CodeType:
        body = self.body
        if body is None:  # An explicit reload or eviction of a previously loaded module.
            body = Path(self.path).read_bytes()
            if hashlib.sha256(body).digest() != self.digest:
                raise ImportError("源码已更新，请在空闲后重启服务或重新连接 MCP。")
        return self.source_to_code(body, self.path)


def _files(root: Path) -> list[Path]:
    """The sources Python could import. An editor's lock link or an unreadable file is not one."""
    return [path for path in root.rglob("*.py") if path.is_file() and os.access(path, os.R_OK)]


def _module_name(root: Path, path: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join((root.name, *parts))


class _Snapshot:
    def __init__(self, root: Path, process: _Process):
        self.root = root
        self.process = process
        self.sources = {}
        for path in _files(root):
            name = _module_name(root, path)
            with suppress(OSError):  # removed since it was listed, as while switching branches
                self.sources[name] = _Source(name, path)

    def find_spec(self, fullname: str, path=None, target: ModuleType | None = None) -> ModuleSpec | None:
        if not fullname.startswith(self.root.name + "."):
            return None
        source = self.sources.get(fullname)
        if source is not None:
            return spec_from_file_location(fullname, source.path, loader=source)
        # A new module may depend on definitions that this process never loaded.
        if PathFinder.find_spec(fullname, path) is not None:
            raise ModuleNotFoundError(self.hint(), name=fullname)
        return None

    def changed(self) -> bool:
        """Check only on a health or notice request. A timestamp change alone is harmless."""
        try:
            paths = _files(self.root)
            if len(paths) != len(self.sources):
                return True
            for path in paths:
                source = self.sources.get(_module_name(self.root, path))
                if source is None or source.changed(path):
                    return True
        except OSError:
            return True
        return False

    def hint(self) -> str:
        if self.process == "stdio":
            return "源码已更新。请在当前工作结束后重新连接 MCP，或重开宿主会话。"
        return "源码已更新。请在成员空闲后按原启动方式重启 AI Team OS 服务。"


@asynccontextmanager
async def serving(process: _Process) -> AsyncIterator[None]:
    """Scope the finder to a serving process. Normal imports and sys.modules doubles still work."""
    snapshot = await asyncio.to_thread(_Snapshot, _ROOT, process)
    sys.meta_path.insert(sys.meta_path.index(PathFinder), snapshot)
    try:
        yield
    finally:
        sys.meta_path.remove(snapshot)


def update_hint() -> str | None:
    """Read on a worker thread, never on the request loop."""
    for finder in sys.meta_path:
        if isinstance(finder, _Snapshot):
            return finder.hint() if finder.changed() else None
    return None
