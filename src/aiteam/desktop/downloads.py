"""Desktop artifact names. The public release notice still selects stable versions only."""

from __future__ import annotations

import re
from dataclasses import dataclass

RELEASE_ROOT = "https://github.com/CronusL-1141/AI-company/releases/"
MANIFEST = "desktop-candidate.json"
CHECKSUMS = "SHA256SUMS"
_NUMBER = r"(?:0|[1-9][0-9]*)"
_STABLE = rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}"
_VERSION = re.compile(rf"{_STABLE}(?:-beta\.[1-9][0-9]*)?")


def valid_version(value: object) -> bool:
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


@dataclass(frozen=True)
class Installer:
    key: str
    target: str
    kind: str

    def filename(self, version: str) -> str:
        if not valid_version(version):
            raise ValueError("Expected a stable or numbered beta desktop version")
        suffix = "-setup.exe" if self.kind == "nsis" else "." + self.kind
        return f"AI-Team-OS-{version}-{self.key}{suffix}"


INSTALLERS = (
    Installer("macos-arm64", "aarch64-apple-darwin", "dmg"),
    Installer("macos-x64", "x86_64-apple-darwin", "dmg"),
    Installer("windows-x64", "x86_64-pc-windows-msvc", "nsis"),
    Installer("linux-deb", "x86_64-unknown-linux-gnu", "deb"),
    Installer("linux-rpm", "x86_64-unknown-linux-gnu", "rpm"),
)
TARGETS = tuple(dict.fromkeys(item.target for item in INSTALLERS))


def package_filename(version: str, target: str) -> str:
    if not valid_version(version) or target not in TARGETS:
        raise ValueError("Invalid desktop update version or target")
    return f"AI-Team-OS-{version}-{target}.tar.xz"


def names(version: str) -> list[str]:
    return [*(item.filename(version) for item in INSTALLERS), CHECKSUMS, MANIFEST]


def complete(release: dict) -> bool:
    """Only advertise a full, uploaded desktop release. Source-only tags continue to work."""
    tag = release.get("tag_name")
    assets = release.get("assets")
    if not isinstance(tag, str) or not re.fullmatch("v" + _STABLE, tag) or not isinstance(assets, list):
        return False
    wanted = set(names(tag[1:]))
    uploaded = set()
    for entry in assets:
        if not isinstance(entry, dict):
            continue
        name, size = entry.get("name"), entry.get("size")
        if not isinstance(name, str) or name not in wanted:
            continue
        if name in uploaded or type(size) is not int or size <= 0 or entry.get("state") != "uploaded":
            return False
        uploaded.add(name)
    return uploaded == wanted


def links(version: str) -> dict[str, str]:
    if not re.fullmatch(_STABLE, version):
        raise ValueError("Public releases require a stable version")
    base = RELEASE_ROOT + f"download/v{version}/"
    return {item.key: base + item.filename(version) for item in INSTALLERS}
