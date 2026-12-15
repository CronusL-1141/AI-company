"""Orca owns its generated Codex account and shared runtime homes."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

_ACCOUNTS = "codex-accounts"
_LEGACY = "codex-runtime-home"
_MARKER = ".orca-managed-home"


def _roots(*, include_override: bool = True) -> Iterator[Path]:
    yield Path.home() / "Library/Application Support/orca"
    configured = os.environ.get("ORCA_USER_DATA_PATH") if include_override else None
    if configured:
        yield Path(configured).expanduser().absolute()


def _reserved(home: Path, root: Path) -> bool:
    if not home.is_relative_to(root):
        return False
    parts = home.relative_to(root).parts
    return parts == (_LEGACY, "home") or (len(parts) == 3 and parts[0] == _ACCOUNTS and parts[-1] == "home")


class Mirrors:
    """Use the same source tree's link policy as the calling installer or runtime."""

    def __init__(self, paths: ModuleType):
        self.paths = paths

    def managed_path(self, home: Path) -> bool:
        """Protect Orca's reserved paths and aliases to them, even before a mirror exists."""
        home = home.expanduser().absolute()
        roots = tuple(_roots())
        if any(_reserved(home, root) for root in roots):
            return True
        try:
            physical = home.resolve()
        except (OSError, RuntimeError):
            return False
        for root in roots:
            try:
                if _reserved(physical, root.resolve()):
                    return True
            except (OSError, RuntimeError):
                continue
        account = physical.parent
        # A verified live home can come from a relocated Orca application directory
        # whose ORCA_USER_DATA_PATH was set only for Orca itself.
        return physical.name == "home" and account.parent.name == _ACCOUNTS and self._owns_account(physical, account)

    def require_direct_home(self, home: Path, default: Path) -> None:
        if self.managed_path(home):
            raise ValueError(f"{home} 由 Orca 管理。请更新默认 Codex home {default}，"
                             "再从 Orca 新启动该账号的 Codex。")

    def source_home(self, home: Path, default: Path) -> Path:
        """The install backing an Orca mirror, or the user's own selected home."""
        return default if self.managed_path(home) else home

    def inspection_source(self, home: Path, default: Path) -> Path | None:
        """A reserved name prevents writes. Reading a mirror also requires an existing account.

        The caller must still verify the particular hook or helper against this source.
        """
        if not self.managed_path(home):
            return home
        if self.managed_path(default) or not default.is_dir():
            return None
        home = home.resolve(strict=True)
        account = home.parent
        if account.parent.name == _ACCOUNTS:
            return default if self._owns_account(home, account) else None
        if account.name == _LEGACY and self._real_dir(account) and self._real_dir(home):
            return default
        return None

    def _real_dir(self, path: Path) -> bool:
        return self.paths.signature(path.parent, path)[0] == "present" and path.is_dir()

    def _owns_account(self, home: Path, account: Path) -> bool:
        if not (self._real_dir(account) and self._real_dir(home)):
            return False
        marker = home / _MARKER
        expected = os.fsencode(account.name)
        seen = self.paths.inspect(home, marker, limit=len(expected) + 1)
        return seen.kind == "file" and seen.data in (expected, expected + b"\n")

    def homes(self, *, include_override: bool = True) -> Iterator[Path]:
        """Discover Orca mirrors without reading account settings or credentials."""
        for root in dict.fromkeys(_roots(include_override=include_override)):
            accounts = root / _ACCOUNTS
            if self._real_dir(accounts):
                try:
                    children = sorted(accounts.iterdir())
                except OSError:
                    children = []
                for account in children:
                    home = account / "home"
                    if self._owns_account(home, account):
                        yield home
            legacy = root / _LEGACY
            if self._real_dir(legacy) and self._real_dir(legacy / "home"):
                yield legacy / "home"
