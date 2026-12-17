"""Publish an approved desktop candidate through the site's dedicated object store."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from pathlib import Path

from packaging.version import Version

from . import feeds
from .readback import ReadbackError, Website
from .retention import archive_key, archive_versions, prune
from .s3 import S3, S3Error

SYSTEMS = ("macos", "windows", "linux")


class PublicationError(RuntimeError):
    """A precondition for releasing these bytes was not met."""


def _artifacts(data: dict) -> Iterator[tuple[str, dict]]:
    for group, prefix in (("installers", "installers"), ("packages", "update")):
        for entry in data[group].values():
            yield f"{prefix}/{entry['file']}", entry


def _check_forward(previous: tuple[bytes, str] | None, version: str, body: bytes) -> None:
    if previous and previous[0] != body and Version(feeds.decode(previous[0])["version"]) >= Version(version):
        raise PublicationError("禁止降级或更换同版本内容，撤回测试版请用 rollback。")


class Publisher:
    def __init__(self, store: S3, site: Website) -> None:
        self.store = store
        self.site = site

    def _read_files(self, data: dict) -> None:
        for key, entry in _artifacts(data):
            self.site.artifact(key, entry)

    def _point(self, channel: str, body: bytes, previous: tuple[bytes, str] | None) -> None:
        key = f"update/{channel}.json"
        if previous is None or previous[0] != body:
            self.store.put(key, body, etag=previous[1] if previous else None)
        try:
            self.site.channel(key, body)
        except ReadbackError as error:
            raise PublicationError(f"{channel} 清单已写入，站点回读失败，请核对后重试。{error}") from None

    def rehearse(self, folder: Path, body: bytes) -> None:
        data = feeds.verify_candidate(folder, body)
        archived = archive_key(data["version"])
        saved = self.store.read(archived)
        if saved and saved[0] != body:
            raise PublicationError("此版本已经归档，请沿用原清单，内容有改动则升版。")
        previous = self.store.read("update/rehearsal.json")
        _check_forward(previous, data["version"], body)
        _check_forward(self.store.read("update/beta.json"), data["version"], body)
        for key, entry in _artifacts(data):
            if not self.store.exists(key):
                self.store.create_file(key, folder / entry["file"])
        self._read_files(data)
        if not saved:
            self.store.put(archived, body)
            if self._saved(data["version"]) != body:
                raise PublicationError("归档清单回读不一致。")
        self._point("rehearsal", body, previous)
        self._prune()

    def _saved(self, version: str) -> bytes:
        saved = self.store.read(archive_key(version))
        if saved is None or feeds.decode(saved[0])["version"] != version:
            raise PublicationError("版本归档不存在或版本不一致。")
        return saved[0]

    def _require_rehearsal(self, body: bytes) -> None:
        rehearsal = self.store.read("update/rehearsal.json")
        if rehearsal is None or rehearsal[0] != body:
            raise PublicationError("演练清单已变化，请核实三系统验收对应的版本。")

    def _check_history(self, version: str, beta: tuple[bytes, str] | None) -> None:
        # A failed rehearsal cleanup can leave an untested archive between the public and staged versions.
        current = feeds.decode(beta[0])["version"] if beta else None
        if current == version:
            return  # A prior switch succeeded. Retry its readback and cleanup.
        if beta and self._saved(current) != beta[0]:
            raise PublicationError("当前测试版与归档不一致，无法保证撤回。")
        stable = self.store.read("update/stable.json")
        released = feeds.decode(stable[0])["version"] if stable else None
        for saved in archive_versions(self.store):
            if saved == released or Version(saved) >= Version(version):
                continue
            if not current or Version(saved) > Version(current):
                raise PublicationError("跳过的演练版尚未清理，请先用原清单重试 rehearse。")

    def promote(self, body: bytes, *, tested: Collection[str]) -> None:
        """Publish the exact rehearsal after the operator confirms all three system runs."""
        if set(tested) != set(SYSTEMS):
            raise PublicationError("须完成 macOS、Windows 和 Linux 的真实更新演练。")
        data = feeds.decode(body)
        version = data["version"]
        if self._saved(version) != body:
            raise PublicationError("本地清单和归档不一致。")
        self._require_rehearsal(body)
        self.site.channel("update/rehearsal.json", body)
        channels = ("beta",) if "-" in version else ("stable", "beta")
        previous = {channel: self.store.read(f"update/{channel}.json") for channel in channels}
        for entry in previous.values():
            _check_forward(entry, version, body)
        self._check_history(version, previous["beta"])
        self._read_files(data)
        self._require_rehearsal(body)
        for channel in channels:
            self._point(channel, body, previous[channel])
        self._prune()

    def rollback(self, version: str) -> None:
        """Withdraw an offer without changing the installed version on any computer."""
        body = self._saved(version)
        previous = self.store.read("update/beta.json")
        if not previous:
            raise PublicationError("没有可撤回的测试版清单。")
        if previous[0] != body and Version(feeds.decode(previous[0])["version"]) <= Version(version):
            raise PublicationError("撤回只能指向已归档的更早版本。")
        self._read_files(feeds.decode(body))
        self._point("beta", body, previous)
        self._prune()

    def _prune(self) -> None:
        try:
            prune(self.store)
        except (ValueError, S3Error) as error:
            raise PublicationError(f"清单已经切换，旧版清理未完成，请核对后重试。{error}") from None
