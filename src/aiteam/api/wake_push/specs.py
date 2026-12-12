"""Wake policy by message origin (wake-native-local-design §3.8)."""

from __future__ import annotations

from dataclasses import dataclass

from aiteam.types import WakeSource


@dataclass(frozen=True)
class SourceSpec:
    allow_unknown_sender: bool


SOURCE_SPECS = {
    WakeSource.CHANNEL: SourceSpec(allow_unknown_sender=True),
    WakeSource.LAN: SourceSpec(allow_unknown_sender=False),
}


def spec_for(source: WakeSource) -> SourceSpec:
    return SOURCE_SPECS[source]
