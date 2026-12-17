"""Select desktop jobs before GitHub schedules any native runners."""

import json
import os

_WINDOWS = "x86_64-pc-windows-msvc"
_LINUX = "x86_64-unknown-linux-gnu"

_NATIVE = (
    {"target": "aarch64-apple-darwin", "runner": "macos-15", "signer": "desktop-sign-macos-arm64",
     "environment": "desktop-release-macos"},
    {"target": "x86_64-apple-darwin", "runner": "macos-15-intel", "signer": "desktop-sign-macos-intel",
     "environment": "desktop-release-macos"},
    {"target": _WINDOWS, "runner": "windows-2025", "signer": "desktop-sign-windows-x64",
     "environment": "desktop-release-windows"},
    {"target": _LINUX, "runner": "ubuntu-22.04", "signer": "desktop-sign-linux-x64",
     "environment": "desktop-release-linux"},
)
_INSTALL = (
    {"key": "linux-deb", "target": _LINUX, "runner": "ubuntu-22.04", "image": "debian:bookworm-slim"},
    {"key": "linux-rpm", "target": _LINUX, "runner": "ubuntu-22.04", "image": "fedora:43"},
    {"key": "windows-x64", "target": _WINDOWS, "runner": "windows-2025"},
)


def main() -> None:
    target = os.environ["TARGET"]
    if target != "all" and not any(row["target"] == target for row in _NATIVE):
        raise SystemExit(f"Unknown desktop target: {target}")
    for name, jobs in (("native", _NATIVE), ("install", _INSTALL)):
        selected = [row for row in jobs if target == "all" or row["target"] == target]
        print(f"{name}={json.dumps(selected)}")


if __name__ == "__main__":
    main()
