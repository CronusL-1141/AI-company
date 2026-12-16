"""One native quota reading, kept only if the login it was read for stayed put.

Reads quota only. What the account used is in the session logs, recorded by
``codex_usage_recorder`` and added up when an estimate is read (``plan_window_usage``).
Authentication files are only stat'ed, never read.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiteam.paths import codex_home
from aiteam.services.codex_account_capture import CodexAccountCaptureError, capture_plan_quota
from aiteam.services.codex_usage_sources import journal_directories
from aiteam.types import PlanUsageSnapshot, PricingAccount, PricingQuotaSnapshot

LoginFence = tuple[tuple[int, ...] | None, ...]


def login_fence(root: Path) -> LoginFence:
    """The file identity of a home's login and configuration: it changes when either is rewritten."""
    metadata = []
    for name in ("auth.json", "config.toml"):
        path = root / name
        if path.is_symlink():
            raise OSError("local source metadata is not a regular file")
        try:
            stat = path.stat()
        except FileNotFoundError:
            metadata.append(None)
            continue
        if not path.is_file():
            raise OSError("local source metadata is not a regular file")
        metadata.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(metadata)


def _login_source() -> tuple[Path, LoginFence]:
    root = codex_home().resolve(strict=True)
    if not journal_directories(root):
        raise OSError("local source is unavailable")
    fence = login_fence(root)
    if fence[0] is None:
        raise OSError("local source has no login")
    return root, fence


async def capture_local_plan() -> tuple[PricingAccount, list[PricingQuotaSnapshot], list[PlanUsageSnapshot]]:
    """The native quota of the local login; an error when the login changed while reading it."""
    try:
        before = await asyncio.to_thread(_login_source)
    except (OSError, ValueError) as error:
        raise CodexAccountCaptureError("本机账号来源暂不可确认，此次额度未保存，请重试。") from error
    captured = await capture_plan_quota()
    try:
        after = await asyncio.to_thread(_login_source)
    except (OSError, ValueError) as error:
        raise CodexAccountCaptureError("采样期间账号来源发生变化，此次额度未保存，请重试。") from error
    if before != after:
        raise CodexAccountCaptureError("采样期间账号来源发生变化，此次额度未保存，请重试。")
    return captured
