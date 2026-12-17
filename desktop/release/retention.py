"""Prune superseded desktop releases using only their immutable manifests and exact names."""

from __future__ import annotations

from packaging.version import Version

from aiteam.desktop.downloads import INSTALLERS, TARGETS, package_filename, valid_version

from . import feeds
from .s3 import S3


def archive_key(version: str) -> str:
    if not valid_version(version):
        raise ValueError("无效的桌面版本号。")
    return f"manifests/{version}.json"


def archive_versions(store: S3) -> set[str]:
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


def _channels(store: S3) -> dict[str, bytes]:
    return {name: saved[0] for name in feeds.CHANNELS if (saved := store.read(f"update/{name}.json"))}


def _protected(store: S3, channels: dict[str, bytes], archives: set[str]) -> set[str]:
    current = {name: feeds.decode(raw)["version"] for name, raw in channels.items()}
    keep = set(current.values())
    if beta := current.get("beta"):
        earlier = [v for v in archives if Version(v) < Version(beta)]
        if earlier:
            keep.add(max(earlier, key=Version))
    for version in keep:
        saved = store.read(archive_key(version))
        if version not in archives or not saved or feeds.decode(saved[0])["version"] != version:
            raise ValueError("当前版本或上一版的归档缺失。")
        if any(channels[name] != saved[0] for name, v in current.items() if v == version):
            raise ValueError("线上清单与版本归档不一致。")
    return keep


def prune(store: S3) -> None:
    """Run after verified publication. Delete the receipt last so a retry can resume."""
    channels = _channels(store)
    if not channels:
        raise ValueError("没有有效的发布清单。")
    archives = archive_versions(store)
    keep = _protected(store, channels, archives)
    files = _inventory(store)
    if any(files.get(version) != _keys(version) for version in keep):
        raise ValueError("当前版本或上一版文件不全。")
    newest = max(map(Version, keep))
    for version in sorted((archives | files.keys()) - keep, key=Version):
        if Version(version) > newest:
            continue  # A newer upload may still be in progress.
        if _channels(store) != channels:
            raise ValueError("清理途中清单已变化。")
        for key in sorted(files.get(version, set())):
            store.delete(key)
        if version in archives:
            store.delete(archive_key(version))
