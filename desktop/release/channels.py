"""What each channel offers at one moment, and the versions it may move to or go back to.

Stable and beta follow the same rules. The one difference is in feeds.carriers: stable takes no betas.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Self

from packaging.version import Version

from . import feeds
from .s3 import S3


@dataclass(frozen=True)
class Offer:
    """A feed as read from the store, with the ETag needed to replace it."""

    version: str
    body: bytes
    etag: str


@dataclass(frozen=True)
class Channels:
    offers: Mapping[str, Offer]

    @classmethod
    def read(cls, store: S3) -> Self:
        offers = {}
        for name in feeds.CHANNELS:
            if saved := store.read(feeds.key(name)):
                offers[name] = Offer(feeds.decode(saved[0])["version"], *saved)
        return cls(offers)

    def _reached(self, channel: str, version: str) -> bool:
        offer = self.offers.get(channel)
        return offer is not None and Version(version) <= Version(offer.version)

    def released(self, version: str) -> bool:
        """Its own channel has reached it. A later version is uploading, rehearsing, abandoned or withdrawn."""
        return self._reached(feeds.carriers(version)[0], version)

    def destinations(self, version: str) -> list[str]:
        """Where to publish it. A channel that is already further ahead stays where it is."""
        return [name for name in feeds.carriers(version)
                if not self._reached(name, version) or self.offers[name].version == version]

    def earlier(self, channel: str, versions: Iterable[str]) -> list[str]:
        """The releases among these that a channel can go back to, the latest last."""
        return sorted((
            version for version in versions
            if channel in feeds.carriers(version) and self.released(version)
            and self._reached(channel, version) and self.offers[channel].version != version
        ), key=Version)
