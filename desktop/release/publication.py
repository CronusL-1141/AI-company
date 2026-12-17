"""Publish an approved desktop candidate through the site's dedicated object store."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from pathlib import Path

from . import feeds
from .channels import Channels, Offer
from .readback import ReadbackError, Website
from .retention import archive_key, prune, read_archive
from .s3 import S3, S3Error

SYSTEMS = ("macos", "windows", "linux")


class PublicationError(RuntimeError):
    """A precondition for releasing these bytes was not met."""


def _artifacts(data: dict) -> Iterator[tuple[str, dict]]:
    for group, prefix in (("installers", "installers"), ("packages", "update")):
        for entry in data[group].values():
            yield f"{prefix}/{entry['file']}", entry


def _require_new(version: str, body: bytes, online: Channels) -> None:
    """A release only has to move its own channel forward. Repeating the one on offer is a retry."""
    channel = feeds.carriers(version)[0]
    if online.released(version) and online.offers[channel].body != body:
        raise PublicationError(
            f"{version} 不高于 {channel} 通道现在的 {online.offers[channel].version}。正式版只和 stable 比，"
            f"测试版只和 beta 比。要撤回请用 rollback {channel}。"
        )


class Publisher:
    def __init__(self, store: S3, site: Website) -> None:
        self.store = store
        self.site = site

    def _read_files(self, data: dict) -> None:
        # Nearly a gigabyte from the site can take longer than the store keeps an idle connection open.
        self.store.disconnect()
        for key, entry in _artifacts(data):
            self.site.artifact(key, entry)

    def _point(self, channel: str, body: bytes, previous: Offer | None) -> None:
        key = feeds.key(channel)
        if previous is None or previous.body != body:
            self.store.put(key, body, etag=previous.etag if previous else None)
        try:
            self.site.channel(key, body)
        except ReadbackError as error:
            raise PublicationError(f"{channel} 清单已写入，站点回读失败，请核对后重试。{error}") from None

    def rehearse(self, folder: Path, body: bytes) -> None:
        data = feeds.verify_candidate(folder, body)
        version = data["version"]
        saved = self.store.read(archive_key(version))
        if saved and saved[0] != body:
            raise PublicationError("此版本已经归档，请沿用原清单，内容有改动则升版。")
        online = Channels.read(self.store)
        _require_new(version, body, online)
        for key, entry in _artifacts(data):
            if not self.store.exists(key):
                self.store.create_file(key, folder / entry["file"])
        self._read_files(data)
        if not saved:
            self.store.put(archive_key(version), body)
            if self._saved(version) != body:
                raise PublicationError("归档清单回读不一致。")
        self._point("rehearsal", body, online.offers.get("rehearsal"))
        self._prune("演练清单已写入")

    def _saved(self, version: str) -> bytes:
        archived = read_archive(self.store, version)
        if archived is None:
            raise PublicationError("版本归档不存在或版本不一致。")
        return archived

    def _require_rehearsal(self, body: bytes) -> None:
        rehearsal = self.store.read(feeds.key("rehearsal"))
        if rehearsal is None or rehearsal[0] != body:
            raise PublicationError("演练清单已变化，请核实三系统验收对应的版本。")

    def promote(self, body: bytes, *, tested: Collection[str]) -> None:
        """Publish the exact rehearsal after the operator confirms all three system runs."""
        if set(tested) != set(SYSTEMS):
            raise PublicationError("须完成 macOS、Windows 和 Linux 的真实更新演练。")
        data = feeds.decode(body)
        version = data["version"]
        if self._saved(version) != body:
            raise PublicationError("本地清单和归档不一致。")
        self._require_rehearsal(body)
        self.site.channel(feeds.key("rehearsal"), body)
        online = Channels.read(self.store)
        _require_new(version, body, online)
        if not online.released(version):
            # Once the channel moves, an abandoned rehearsal left by an interrupted cleanup would count as released.
            self._prune("用户清单尚未切换")
        self._read_files(data)
        self._require_rehearsal(body)
        for channel in online.destinations(version):
            self._point(channel, body, online.offers.get(channel))
        self._prune("清单已经切换")

    def rollback(self, channel: str, version: str) -> None:
        """Withdraw a channel's offer without changing the installed version on any computer."""
        body = self._saved(version)
        online = Channels.read(self.store)
        previous = online.offers.get(channel)
        if previous is None:
            raise PublicationError(f"{channel} 通道还没有清单，无从撤回。")
        if previous.body != body and not online.earlier(channel, [version]):
            raise PublicationError(f"{channel} 通道现在是 {previous.version}，只能撤回到它发布过的更早版本。")
        self._read_files(feeds.decode(body))
        self._point(channel, body, previous)
        self._prune("清单已经切换")

    def _prune(self, progress: str) -> None:
        try:
            prune(self.store)
        except (ValueError, S3Error) as error:
            raise PublicationError(f"{progress}，旧版清理未完成，请核对后重跑同一条命令。{error}") from None
