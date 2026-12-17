"""Prune superseded desktop releases using only their immutable manifests and exact names."""

from __future__ import annotations

from packaging.version import Version

from aiteam.desktop.downloads import INSTALLERS, TARGETS, package_filename, valid_version

from . import feeds
from .channels import Channels
from .s3 import S3


def archive_key(version: str) -> str:
    if not valid_version(version):
        raise ValueError("无效的桌面版本号。")
    return f"manifests/{version}.json"


def read_archive(store: S3, version: str) -> bytes | None:
    """The manifest this version was rehearsed with, or None when it is missing or names another version."""
    saved = store.read(archive_key(version))
    return saved[0] if saved and feeds.decode(saved[0])["version"] == version else None


def _archived(store: S3) -> set[str]:
    archives = set()
    for key in store.keys("manifests/"):
        version = key.removeprefix("manifests/").removesuffix(".json")
        if valid_version(version) and key == archive_key(version):
            archives.add(version)
    return archives


def _keys(version: str) -> set[str]:
    return {f"installers/{spec.filename(version)}" for spec in INSTALLERS} | {
        f"update/{package_filename(version, target)}" for target in TARGETS
    }


def _inventory(store: S3) -> dict[str, set[str]]:
    """Include older partial uploads, but only within the two published namespaces."""
    files: dict[str, set[str]] = {}
    for prefix in ("installers/AI-Team-OS-", "update/AI-Team-OS-"):
        for key in store.keys(prefix):
            version, _, tail = key.removeprefix(prefix).partition("-")
            if tail.startswith("beta."):
                version += "-" + tail.partition("-")[0]
            if valid_version(version) and key in _keys(version):
                files.setdefault(version, set()).add(key)
    return files


def _retained(store: S3, online: Channels, complete: set[str]) -> set[str]:
    """What the feeds point to, and for each public channel the release it can go back to."""
    keep = {offer.version for offer in online.offers.values()}
    for channel in feeds.PUBLIC:
        keep.update(online.earlier(channel, complete)[-1:])
    for version in sorted(keep, key=Version):
        archived = read_archive(store, version)
        if version not in complete or archived is None:
            raise ValueError(f"{version} 的归档或文件不全，请用它的原候选和原清单重跑 rehearse 补齐。")
        if any(offer.body != archived for offer in online.offers.values() if offer.version == version):
            raise ValueError("线上清单与版本归档不一致。")
    return keep


def prune(store: S3) -> None:
    """Delete what no channel keeps, unless it may still be uploading. The archive goes last, so a retry resumes."""
    online = Channels.read(store)
    if not online.offers:
        raise ValueError("没有有效的发布清单。")
    archives = _archived(store)
    files = _inventory(store)
    # A partly deleted release is the rest of an interrupted cleanup. No channel can go back to it.
    keep = _retained(store, online, {version for version in archives if files.get(version) == _keys(version)})
    for version in sorted((archives | files.keys()) - keep, key=Version):
        if version not in archives and not online.released(version):
            continue  # The archive is written after the last file, so this upload may still be running.
        if Channels.read(store) != online:
            raise ValueError("清理途中清单已变化。")
        for key in sorted(files.get(version, set())):
            store.delete(key)
        if version in archives:
            store.delete(archive_key(version))
