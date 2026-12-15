"""Offline assembly of one version's complete CPython installation."""

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from email import policy
from email.parser import BytesParser
from itertools import product
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .assets import (
    APP_EXTRA,
    APP_NAME,
    PACKAGE_VERSION,
    WHEEL_FILENAME,
    BundleError,
    cpython_asset,
    locked_wheels,
    require_native_target,
)

RUNTIME_PROBE = """
import json, ssl, sqlite3, sys, sysconfig
from pip._vendor.packaging.tags import sys_tags

print(json.dumps({
    "version": ".".join(str(part) for part in sys.version_info[:3]),
    "site": sysconfig.get_path("purelib"),
    "scripts": sysconfig.get_path("scripts"),
    "tags": [str(tag) for tag in sys_tags()],
}))
"""
WINDOWS_MODULE_PATH = "DLLs\nLib\n.\nLib/site-packages\nimport site\n"


def _snapshot(source: Path, destination: Path, description: str) -> Path:
    if not source.is_file():
        raise BundleError(f"Missing {description}: {source}")
    shutil.copyfile(source, destination)
    return destination


def _wheel_metadata(path: Path) -> tuple[str, str, list[str]]:
    try:
        with ZipFile(path) as wheel:
            records = [
                name for name in wheel.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            ]
            if len(records) != 1:
                raise BundleError(f"Expected one wheel METADATA file: {path.name}")
            metadata = BytesParser(policy=policy.default).parsebytes(wheel.read(records[0]))
    except BadZipFile as error:
        raise BundleError(f"Invalid wheel archive: {path.name}") from error
    if any("@" in requirement.partition(";")[0] for requirement in metadata.get_all("Requires-Dist", [])):
        raise BundleError(f"Offline assembly cannot use a direct dependency URL in {path.name}")
    name = re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower()
    version = metadata.get("Version", "")
    if not name or not PACKAGE_VERSION.fullmatch(version):
        raise BundleError(f"Missing or invalid wheel project name or version: {path.name}")
    return name, version, metadata.get_all("Provides-Extra", [])


def _private_environment(work: Path) -> dict[str, str]:
    windows_environment = ("SYSTEMROOT", "WINDIR", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432")
    env = {key: os.environ[key] for key in windows_environment if key in os.environ} if os.name == "nt" else {}
    env.update({
        key: str(work)
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMPDIR", "TMP", "TEMP")
    })
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def _run_python(python: Path, work: Path, *args: str) -> str:
    completed = subprocess.run(
        [str(python), "-I", "-B", "-X", "utf8", *args],
        cwd=work, env=_private_environment(work), capture_output=True, encoding="utf-8", timeout=240,
    )
    if completed.returncode:
        details = completed.stderr.strip() or completed.stdout.strip()
        raise BundleError(f"Bundled Python {args[0]} failed ({completed.returncode}): {details}")
    return completed.stdout


def _require_supported_wheel(filename: str, tags: set[str], target: str) -> None:
    tag_parts = filename.removesuffix(".whl").rsplit("-", 3)
    if len(tag_parts) != 4:
        raise BundleError(f"Missing compatibility tags in wheel filename: {filename}")
    _, interpreter, abi, platform = tag_parts
    combinations = product(interpreter.split("."), abi.split("."), platform.split("."))
    if not any("-".join(tag) in tags for tag in combinations):
        raise BundleError(f"Wheel is incompatible with {target}: {filename}")


def _remove_generated_scripts(scripts: Path, existing: set[Path], site: Path) -> None:
    # pip emits console launchers with the temporary interpreter's absolute path.
    # The stable desktop launchers expose the application's command entry points.
    generated = set(scripts.glob("*")) - existing
    for path in generated:
        if not path.is_file():
            raise BundleError(f"Unexpected installed script directory: {path.name}")
        path.unlink()
    if not generated:
        return
    removed = {path.resolve() for path in generated}
    for record in site.glob("*.dist-info/RECORD"):
        with record.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
        kept = [row for row in rows if (site / row[0]).resolve() not in removed]
        if kept != rows:
            with record.open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, lineterminator="\n").writerows(kept)


def _install(
    target: str, python_version: str, payload: Path, work: Path, wheelhouse: Path, requirements: Path,
) -> None:
    prefix = payload / "python"
    executable = "python.exe" if os.name == "nt" else "bin/python3.12"
    python = prefix / executable
    if not python.is_file():
        raise BundleError(f"Missing CPython executable in archive: python/{executable}")
    if os.name == "nt":
        # The DLL's ._pth also isolates children invoked directly through sys.executable.
        dll_tag = "".join(python_version.split(".")[:2])
        (prefix / f"python{dll_tag}._pth").write_text(WINDOWS_MODULE_PATH, encoding="ascii")
    runtime = json.loads(_run_python(python, work, "-c", RUNTIME_PROBE))
    site, scripts = Path(runtime["site"]).resolve(), Path(runtime["scripts"]).resolve()
    if runtime["version"] != python_version or not all(
        path.is_relative_to(prefix.resolve()) for path in (site, scripts)
    ):
        raise BundleError(f"Bundled Python has an unexpected version or installation path: {target}")
    tags = set(runtime["tags"])
    for wheel in wheelhouse.glob("*.whl"):
        _require_supported_wheel(wheel.name, tags, target)
    existing = set(scripts.glob("*"))
    _run_python(
        python, work, "-m", "pip", "--disable-pip-version-check", "--no-cache-dir", "--no-input",
        "install", "--no-index", "--only-binary=:all:", "--find-links", str(wheelhouse),
        "--require-hashes", "--no-compile", "--ignore-installed", "--no-warn-script-location",
        "-r", str(requirements),
    )
    _remove_generated_scripts(scripts, existing, site)
    _run_python(python, work, "-m", "pip", "--disable-pip-version-check", "check")


def _stage_wheels(target: str, python_version: str, source: Path, app: Path, wheelhouse: Path) -> Path:
    wheelhouse.mkdir()
    pins = []
    for wheel in locked_wheels(target, python_version):
        filename = wheel.asset.filename
        path = _snapshot(source / filename, wheelhouse / filename, "locked wheel")
        wheel.asset.verify(path, "Locked wheel")
        name, version, _ = _wheel_metadata(path)
        if (name, version) != (wheel.name, wheel.version):
            raise BundleError(f"Locked wheel metadata does not match its pin: {filename}")
        pins.append(f"{name}=={version} --hash=sha256:{wheel.asset.sha256}")
    if not WHEEL_FILENAME.fullmatch(app.name) or not app.name.startswith("ai_team_os-"):
        raise BundleError(f"Expected an ai-team-os application wheel: {app.name}")
    app = _snapshot(app, wheelhouse / app.name, "application wheel")
    name, version, extras = _wheel_metadata(app)
    if name != APP_NAME or APP_EXTRA not in extras:
        raise BundleError(f"Application wheel must provide {APP_NAME}[{APP_EXTRA}]: {app.name}")
    with app.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    pins.append(f"{name}[{APP_EXTRA}]=={version} --hash=sha256:{digest}")
    requirements = wheelhouse.parent / "requirements.txt"
    requirements.write_text("\n".join(pins) + "\n", encoding="utf-8")
    return requirements


def assemble(
    *, target: str, build_id: str, cpython_archive: Path, application_wheel: Path, wheel_dir: Path, version_dir: Path,
) -> Path:
    """Assemble Python and wheels offline, publishing only a completed version locally."""
    require_native_target(target)
    python_version, cpython = cpython_asset(target)
    # Resolve the parent while keeping the final name, so a dangling output link is also rejected.
    version_dir = version_dir.parent.resolve() / version_dir.name
    if version_dir.exists() or version_dir.is_symlink():
        raise BundleError(f"Version directory already exists for build {build_id!r}: {version_dir}")
    version_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".desktop-bundle-", dir=version_dir.parent) as directory:
        work = Path(directory)
        archive = _snapshot(cpython_archive, work / cpython.filename, "CPython archive")
        cpython.verify(archive, "CPython archive")
        wheelhouse = work / "wheels"
        requirements = _stage_wheels(target, python_version, wheel_dir, application_wheel, wheelhouse)
        payload = work / "version"
        payload.mkdir()
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(payload, filter="data")
        _install(target, python_version, payload, work, wheelhouse, requirements)
        payload.rename(version_dir)
    return version_dir
