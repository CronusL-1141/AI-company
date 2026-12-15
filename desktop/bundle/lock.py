"""Regenerate the platform wheel lock from the project and its langgraph extra."""

import argparse
import json
import os
import subprocess
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

from packaging.markers import Marker
from packaging.tags import compatible_tags, cpython_tags, mac_platforms
from packaging.utils import parse_wheel_filename

from .assets import APP_EXTRA, ROOT, TARGETS, WHEEL_LOCK, BundleError, cpython_asset, requirements_digest, wheel_asset

MACOS_BASELINE = (11, 0)
GLIBC_BASELINE_MINOR = 35


def _platform_tags(system: str, machine: str) -> list[str]:
    if system == "Darwin":
        return list(mac_platforms(version=MACOS_BASELINE, arch=machine))
    if system == "Windows":
        return ["win_amd64"]
    return [
        *(f"manylinux_2_{minor}_x86_64" for minor in range(GLIBC_BASELINE_MINOR, 4, -1)),
        "manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64",
    ]


def _ranked_tags(system: str, machine: str, version: str) -> dict:
    major, minor, _ = (int(part) for part in version.split("."))
    python_version = (major, minor)
    abi = f"cp{major}{minor}"
    platforms = _platform_tags(system, machine)
    tags = [
        *cpython_tags(python_version, abis=[abi], platforms=platforms),
        *compatible_tags(python_version, interpreter=abi, platforms=platforms),
    ]
    return {tag: rank for rank, tag in reversed(list(enumerate(tags)))}


def _resolve(directory: Path, target: str, version: str, cutoff: str) -> list[dict]:
    uv_platform = target
    if target == TARGETS[("Linux", "x86_64")]:
        uv_platform = f"x86_64-manylinux_2_{GLIBC_BASELINE_MINOR}"
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("UV_", "PIP_"))}
    environment["MACOSX_DEPLOYMENT_TARGET"] = ".".join(map(str, MACOS_BASELINE))
    path = directory / "pylock.toml"
    subprocess.run(
        ["uv", "--no-config", "--no-python-downloads", "pip", "compile", str(ROOT / "pyproject.toml"),
         "--extra", APP_EXTRA, "--python-version", version, "--python-platform", uv_platform,
         "--default-index", "https://pypi.org/simple", "--only-binary", ":all:",
         "--exclude-newer", cutoff, "--format", "pylock.toml", "--output-file", str(path)],
        cwd=ROOT, env=environment, stdout=subprocess.DEVNULL, check=True,
    )
    with path.open("rb") as lock:
        return tomllib.load(lock)["packages"]


def _select_wheel(package: dict, ranks: dict, target: str) -> dict:
    candidates = []
    for wheel in package.get("wheels", []):
        url = wheel["url"]
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        _, _, _, tags = parse_wheel_filename(filename)
        matched = tags.intersection(ranks)
        if matched:
            candidates.append((min(ranks[tag] for tag in matched), filename, wheel))
    if not candidates:
        raise BundleError(f"No matching wheel for {package['name']} {package['version']} on {target}")
    _, filename, chosen = min(candidates, key=lambda candidate: candidate[:2])
    asset = wheel_asset(filename, chosen["hashes"]["sha256"], chosen["url"])
    return {
        "name": package["name"], "version": package["version"],
        "filename": asset.filename, "sha256": asset.sha256, "url": asset.url,
        "targets": [],
    }


def _mark_environment(system: str, machine: str, python_version: str) -> dict[str, str]:
    return {
        "implementation_name": "cpython",
        "implementation_version": python_version,
        "os_name": "nt" if system == "Windows" else "posix",
        "platform_machine": "AMD64" if system == "Windows" else machine,
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": system,
        "platform_version": "",
        "python_full_version": python_version,
        "python_version": python_version.rsplit(".", 1)[0],
        "sys_platform": {"Darwin": "darwin", "Windows": "win32", "Linux": "linux"}[system],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exclude-newer", required=True, help="UTC upload cutoff for the PyPI resolution")
    parser.add_argument("--output", type=Path, default=WHEEL_LOCK)
    args = parser.parse_args()
    python_version, _ = cpython_asset(next(iter(TARGETS.values())))
    wheels = {}
    with tempfile.TemporaryDirectory(prefix="desktop-wheel-lock-") as scratch:
        directory = Path(scratch)
        for (system, machine), target in TARGETS.items():
            ranks = _ranked_tags(system, machine, python_version)
            environment = _mark_environment(system, machine, python_version)
            names = set()
            for package in _resolve(directory, target, python_version, args.exclude_newer):
                marker = package.get("marker")
                if marker and not Marker(marker).evaluate(environment):
                    continue
                wheel = _select_wheel(package, ranks, target)
                if wheel["name"] in names:
                    raise BundleError(f"Resolution has multiple pins for {wheel['name']} on {target}")
                names.add(wheel["name"])
                key = wheel["name"], wheel["filename"], wheel["sha256"]
                wheels.setdefault(key, wheel)["targets"].append(target)
    result = {
        "schema": 1,
        "python_version": python_version,
        "requirements_sha256": requirements_digest(),
        "exclude_newer": args.exclude_newer,
        "wheels": [wheels[key] for key in sorted(wheels)],
    }
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
