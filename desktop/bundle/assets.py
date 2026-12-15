"""Pinned desktop build inputs and the explicit online preparation step."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CPYTHON_LOCK = ROOT / "desktop" / "probes" / "runtime" / "cpython.json"
WHEEL_LOCK = Path(__file__).with_name("wheels.lock.json")
TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Windows", "amd64"): "x86_64-pc-windows-msvc",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}
APP_NAME = "ai-team-os"
APP_EXTRA = "langgraph"
SHA256 = re.compile(r"[a-f0-9]{64}")
PACKAGE_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PACKAGE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*")
WHEEL_FILENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9.!+_-]*\.whl")


class BundleError(ValueError):
    """An input or platform cannot produce the requested bundle."""


@dataclass(frozen=True)
class Asset:
    filename: str
    sha256: str
    url: str

    def verify(self, path: Path, description: str) -> None:
        if not path.is_file():
            raise BundleError(f"Missing {description}: {path}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != self.sha256:
            raise BundleError(f"{description} SHA-256 mismatch: {path}")


@dataclass(frozen=True)
class Wheel:
    name: str
    version: str
    asset: Asset


def require_native_target(target: str) -> None:
    if target not in TARGETS.values():
        raise BundleError(f"Unknown desktop target: {target}")
    system, machine = platform.system(), platform.machine().lower()
    native = TARGETS.get((system, machine))
    host = f"{system} {machine}"
    if system == "Linux" and (
        "CS_GNU_LIBC_VERSION" not in os.confstr_names or not os.confstr("CS_GNU_LIBC_VERSION")
    ):
        native, host = None, f"{host} without glibc"
    if native == "x86_64-apple-darwin":
        translated = subprocess.run(
            ["/usr/bin/arch", "-x86_64", "/usr/sbin/sysctl", "-in", "sysctl.proc_translated"],
            capture_output=True, check=True, text=True, timeout=5,
        )
        if translated.stdout.strip() == "1":
            native, host = None, f"{host} under Rosetta"
    if native != target or sys.maxsize <= 2**32:
        raise BundleError(f"{target} requires a native 64-bit target builder (running {host})")


def cpython_asset(target: str) -> tuple[str, Asset]:
    pinned = json.loads(CPYTHON_LOCK.read_text(encoding="utf-8"))
    version, release = pinned["version"], pinned["release"]
    filename = f"cpython-{version}+{release}-{target}-install_only_stripped.tar.gz"
    url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{release}/{filename}"
    return version, Asset(filename, pinned["sha256"][target], url)


def requirements_digest() -> str:
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        project = tomllib.load(project_file)["project"]
    requirements = {
        "requires-python": project["requires-python"],
        "dependencies": sorted(project["dependencies"]),
        APP_EXTRA: sorted(project["optional-dependencies"][APP_EXTRA]),
    }
    return hashlib.sha256(json.dumps(requirements, sort_keys=True).encode()).hexdigest()


def wheel_asset(filename: str, sha256: str, url: str) -> Asset:
    source = urlsplit(url)
    if (
        not WHEEL_FILENAME.fullmatch(filename)
        or not SHA256.fullmatch(sha256)
        or source.scheme != "https"
        or source.netloc != "files.pythonhosted.org"
        or unquote(source.path.rsplit("/", 1)[-1]) != filename
        or source.query or source.fragment
    ):
        raise BundleError(f"Invalid pinned wheel artifact: {filename!r}")
    return Asset(filename, sha256, url)


def locked_wheels(target: str, python_version: str) -> tuple[Wheel, ...]:
    pinned = json.loads(WHEEL_LOCK.read_text(encoding="utf-8"))
    if (
        pinned["schema"] != 1
        or pinned["python_version"] != python_version
        or pinned["requirements_sha256"] != requirements_digest()
    ):
        raise BundleError("Desktop wheel lock is stale. Regenerate it for the pinned Python and project dependencies.")
    wheels = {}
    for entry in pinned["wheels"]:
        if target not in entry["targets"]:
            continue
        name, version = entry["name"], entry["version"]
        if (
            not PACKAGE_NAME.fullmatch(name)
            or not PACKAGE_VERSION.fullmatch(version)
            or name == APP_NAME
            or name in wheels
        ):
            raise BundleError(f"Invalid or repeated locked package: {name!r}")
        asset = wheel_asset(entry["filename"], entry["sha256"], entry["url"])
        wheels[name] = Wheel(name, version, asset)
    if not wheels:
        raise BundleError(f"No locked wheels for {target}")
    return tuple(wheels.values())


def _prepare_asset(asset: Asset, directory: Path) -> None:
    path = directory / asset.filename
    if path.exists():
        asset.verify(path, "cached asset")
        return
    # Authenticate the download before publishing it to the shared cache.
    with tempfile.TemporaryDirectory(prefix=".download-", dir=directory) as temporary:
        downloaded = Path(temporary) / asset.filename
        with urllib.request.urlopen(asset.url, timeout=90) as response, downloaded.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        asset.verify(downloaded, "downloaded asset")
        downloaded.replace(path)


def prepare(*, target: str, assets_dir: Path) -> tuple[Path, Path]:
    """Download the exact native archive and wheels into a reusable cache."""
    require_native_target(target)
    python_version, cpython = cpython_asset(target)
    wheels = locked_wheels(target, python_version)
    assets_dir = assets_dir.resolve()
    wheel_dir = assets_dir / "wheels"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    # Bound simultaneous outgoing downloads to keep the cache usable on slow connections.
    with ThreadPoolExecutor(max_workers=8) as downloads:
        tasks = [downloads.submit(_prepare_asset, cpython, assets_dir)]
        tasks.extend(downloads.submit(_prepare_asset, wheel.asset, wheel_dir) for wheel in wheels)
        for task in tasks:
            task.result()
    return assets_dir / cpython.filename, wheel_dir
