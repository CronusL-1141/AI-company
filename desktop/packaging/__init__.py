"""Build native desktop candidates from an assembled runtime and the Tauri shell."""

import argparse
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from aiteam.desktop.downloads import valid_version

from .debian import rewrite_deb_version
from .payload import PackagingError, prepare_payload
from .signing import ENV_PREFIX, release_signer, run_release_command

_TOOLS = Path(__file__).resolve().parent
_SOURCE = _TOOLS.parents[1]
_CLI_VERSION = json.loads((_TOOLS / "package.json").read_text(encoding="utf-8"))["devDependencies"]["@tauri-apps/cli"]
_BUNDLE_CONFIG = "bundle.conf.json"
_PLATFORM_CONFIG = "candidate.conf.json"
_SIGNING_MODES = ("none", "release")


@dataclass(frozen=True)
class Target:
    system: str
    machine: str
    formats: tuple[str, ...]
    config: str
    binary_arch: tuple[str, int]


TARGETS = {
    "aarch64-apple-darwin": Target("Darwin", "arm64", ("dmg",), "macos", ("Mach-O", 0x0100000C)),
    "x86_64-apple-darwin": Target("Darwin", "x86_64", ("dmg",), "macos", ("Mach-O", 0x01000007)),
    "x86_64-pc-windows-msvc": Target("Windows", "x86_64", ("nsis",), "windows", ("PE", 0x8664)),
    "x86_64-unknown-linux-gnu": Target("Linux", "x86_64", ("deb", "rpm"), "linux", ("ELF", 62)),
}
_EXTENSIONS = {"dmg": ".dmg", "nsis": "-setup.exe", "deb": ".deb", "rpm": ".rpm"}


def linux_package_version(version: str) -> str:
    """Return the native DEB and RPM version with beta sorting before stable."""
    if valid_version(version) and "-beta." in version:
        return version.replace("-beta.", "~beta.")
    return version


def _require_native_host(target: Target, triple: str) -> None:
    system = platform.system()
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system == "Darwin" and machine == "x86_64":
        hardware = subprocess.run(
            ["/usr/sbin/sysctl", "-in", "hw.optional.arm64"],
            capture_output=True,
            check=True,
        )
        if hardware.stdout.strip() == b"1":
            machine = "x86_64 via Rosetta"
    if system == "Linux" and platform.libc_ver()[0] != "glibc":
        machine += " without glibc"
    if (system, machine) != (target.system, target.machine):
        raise PackagingError(f"{triple} requires a matching native host, got {system} {machine}")


def _require_external(path: Path, shell: Path, payload: Path) -> Path:
    path = path.resolve()
    if any(path.is_relative_to(root) for root in (_SOURCE, shell, payload)) or any(
        (parent / ".git").exists() for parent in (path, *path.parents)
    ):
        raise PackagingError(f"build and candidate paths must be outside the sources and payload: {path}")
    return path


def _environment(cargo_target: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("APPLE_", "TAURI_SIGNING_", "R2_", ENV_PREFIX))
        and name.upper()
        not in {
            "AITEAM_DESKTOP_INVITE",
            "TAURI_PRIVATE_KEY",
            "TAURI_KEY_PASSWORD",
            "TAURI_CONFIG",
            "TAURI_APP_PATH",
            "TAURI_FRONTEND_PATH",
            "TAURI_BUNDLER_DMG_IGNORE_CI",
            "TAURI_SKIP_SIDECAR_SIGNATURE_CHECK",
            "TAURI_WINDOWS_SIGNTOOL_PATH",
            "GNUPGHOME",
        }
    }
    env["CARGO_TARGET_DIR"] = str(cargo_target)
    env["AITEAM_PACKAGING_PYTHON"] = sys.executable
    env["CI"] = "true"  # The DMG script checks this separately from the CLI option.
    return env


def _verified_cli(tauri_cli: Path, env: dict[str, str]) -> list[str]:
    cli = ["node", str(tauri_cli.resolve(strict=True))]
    version = subprocess.run([*cli, "--version"], env=env, capture_output=True, text=True, check=True)
    if version.stdout.strip() != f"tauri-cli {_CLI_VERSION}":
        raise PackagingError(f"expected Tauri CLI {_CLI_VERSION}, got {version.stdout.strip()!r}")
    return cli


def _stage_shell(shell: Path, stage: Path, version: str, target: Target) -> dict:
    shutil.copytree(shell, stage, ignore=shutil.ignore_patterns(".git", "node_modules", "payload", "target"))
    config = json.loads((_TOOLS / f"{target.config}.conf.json").read_text(encoding="utf-8"))
    config["version"] = version
    return config


def _candidate_files(root: Path, fmt: str) -> dict[Path, tuple[int, int, int]]:
    return {
        path: (info.st_ino, info.st_mtime_ns, info.st_size)
        for path in (root / fmt).glob(f"*{_EXTENSIONS[fmt]}")
        if stat.S_ISREG((info := path.lstat()).st_mode) and info.st_size > 0
    }


def _collect_candidates(
    root: Path, before: dict[str, dict[Path, tuple[int, int, int]]], destination: Path
) -> dict[str, Path]:
    destination.mkdir()
    candidates = {}
    for fmt, previous in before.items():
        new = [path for path, stamp in _candidate_files(root, fmt).items() if previous.get(path) != stamp]
        if len(new) != 1:
            raise PackagingError(f"expected one newly generated {fmt} installer in {root / fmt}, got {len(new)}")
        candidates[fmt] = destination / new[0].name
        shutil.copy2(new[0], candidates[fmt])
    return candidates


def _bundle(
    cli: list[str], stage: Path, bundle_dir: Path, triple: str, target: Target, env: dict[str, str],
    *, release: bool,
) -> dict[str, Path]:
    before = {fmt: _candidate_files(bundle_dir, fmt) for fmt in target.formats}
    bundle_types = ("app", *target.formats) if target.system == "Darwin" else target.formats
    command = [
        *cli,
        "build",
        "--ci",
        "--target",
        triple,
        "--bundles",
        ",".join(bundle_types),
        "--config",
        _BUNDLE_CONFIG,
        "--config",
        _PLATFORM_CONFIG,
    ]
    if target.system == "Linux" or (target.system == "Windows" and not release):
        command.append("--no-sign")
    command.extend(("--", "--locked"))
    if release:
        run_release_command("Tauri release packaging", command, env, cwd=stage)
    else:
        subprocess.run(command, cwd=stage, env=env, check=True)
    if target.system == "Darwin" and not release:
        app = bundle_dir / "macos" / "AI Team OS.app"
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], env=env, check=True)
    return _collect_candidates(bundle_dir, before, stage.parent / "candidates")


def build(
    *, target: str, payload: Path, shell: Path, output: Path, tauri_cli: Path,
    cargo_target_dir: Path | None = None, signing: str = "none",
) -> tuple[Path, ...]:
    """Publish one native target's installers to a new output directory."""
    try:
        native = TARGETS.get(target)
        if native is None:
            raise PackagingError(f"unsupported desktop build target: {target}")
        if signing not in _SIGNING_MODES:
            raise PackagingError("unsupported desktop signing mode")
        signer = release_signer(native.system, os.environ) if signing == "release" else None
        _require_native_host(native, target)
        payload, shell = payload.resolve(strict=True), shell.resolve(strict=True)
        output = _require_external(output, shell, payload)
        if output.exists():
            raise PackagingError(f"output directory already exists: {output}")
        if cargo_target_dir is not None:
            cargo_target_dir = _require_external(cargo_target_dir, shell, payload)
            if cargo_target_dir.is_relative_to(output) or output.is_relative_to(cargo_target_dir):
                raise PackagingError("Cargo cache and candidate output must be separate directories")

        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".desktop-build-", dir=output.parent) as tmp:
            work = Path(tmp)
            stage = work / "shell"
            staged_payload = work / "payload"
            version, code = prepare_payload(
                payload, staged_payload, target, native.binary_arch, include_windows_code=signer is not None,
            )
            config = _stage_shell(shell, stage, version, native)
            staged_payload.rename(stage / "payload")
            cargo_target = cargo_target_dir if cargo_target_dir is not None else work / "cargo"
            env = _environment(cargo_target)
            cli = _verified_cli(tauri_cli, env)
            if signer is None:
                for path in code:
                    subprocess.run(
                        ["codesign", "--force", "--sign", "-", str(stage / "payload" / path)], env=env, check=True
                    )
            else:
                signer.prepare(stage, code, config, env)
            (stage / _PLATFORM_CONFIG).write_text(json.dumps(config), encoding="utf-8")

            # An explicitly shared Cargo cache must have a single bundler writer.
            cargo_target.mkdir(parents=True, exist_ok=True)
            lock = cargo_target / ".aiteam-bundle-lock"
            try:
                lock.mkdir()
            except FileExistsError as error:
                raise PackagingError(f"Cargo target cache is already in use: {cargo_target}") from error
            try:
                bundle_dir = cargo_target / target / "release" / "bundle"
                candidates = _bundle(cli, stage, bundle_dir, target, native, env, release=signer is not None)
                if "deb" in candidates:
                    rewrite_deb_version(candidates["deb"], version, linux_package_version(version), env)
                if signer is not None:
                    signer.finalize(candidates, stage, code, bundle_dir, env)
            finally:
                lock.rmdir()
            if output.exists():
                raise PackagingError(f"output directory already exists: {output}")
            (work / "candidates").rename(output)
        return tuple(output / path.name for path in candidates.values())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise PackagingError(str(error)) from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=tuple(TARGETS), required=True)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--shell", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tauri-cli", type=Path, default=_TOOLS / "node_modules/@tauri-apps/cli/tauri.js")
    parser.add_argument("--cargo-target-dir", type=Path)
    parser.add_argument(
        "--signing", choices=_SIGNING_MODES, default="none",
        help="release uses the native platform signing tools and credentials (default: none)",
    )
    options = parser.parse_args()
    try:
        paths = build(**vars(options))
    except PackagingError as error:
        parser.exit(1, f"Desktop packaging failed: {error}\n")
    for path in paths:
        print(path)
