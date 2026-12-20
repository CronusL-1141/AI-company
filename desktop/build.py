"""Build one relocatable payload from a release checkout and a single Dashboard artifact."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from aiteam import __version__
from aiteam.desktop import layout, resources
from aiteam.desktop.resources import ResourceError as BuildError
from aiteam.desktop.resources import verify_resources
from desktop.bundle import assemble
from desktop.bundle.assets import ROOT, cpython_asset, require_native_target

_INPUTS = (
    "LICENSE", "pyproject.toml", "install.py", "scripts/codex_adapter.py", "scripts/codex_runtime.py",
    "scripts/uninstall.py", "plugin/LICENSE", "plugin/hooks", "plugin/harness/codex", "plugin/agent-templates",
    "plugin/agents", "plugin/commands", "plugin/skills", "plugin/config", "plugin/settings.json", "plugin/loop.md",
)


def checked_dashboard(built: Path, shipped: Path) -> dict[str, str]:
    if not layout.dashboard_ready(built):
        raise BuildError(f"Incomplete production Dashboard: {built}")
    hashes = resources.files(built)
    resources.compare(hashes, resources.files(shipped))
    return hashes


def write_resources(version: Path) -> None:
    (version / "resources.json").write_text(json.dumps(resources.inventory(version), indent=2) + "\n", encoding="utf-8")


def material_inputs(*, env: dict[str, str] | None = None) -> tuple[Path, ...]:
    """Return the checkout-relative files included in the adapter materials."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", *_INPUTS], cwd=ROOT, check=True, capture_output=True, env=env,
    ).stdout.decode("utf-8").split("\0")
    return tuple(Path(name) for name in tracked if name)


def _materials(wheel: Path, destination: Path) -> None:
    """Use tracked templates only. Path-loaded helper modules come from the installed wheel's exact bytes."""
    for name in material_inputs():
        source = ROOT / name
        if not source.is_file() or source.is_symlink():
            raise BuildError(f"Missing adapter input: {name}")
        copied = destination / name
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copied)
    for required in _INPUTS:
        if not (destination / required).exists():
            raise BuildError(f"Untracked or empty adapter input: {required}")
    with ZipFile(wheel) as archive:
        for item in archive.namelist():
            name = PurePosixPath(item)
            if name.parts[:1] != ("aiteam",) or name.suffix != ".py":
                continue
            if ".." in name.parts or "\\" in item or ":" in item:
                raise BuildError(f"Invalid application module: {item}")
            module = destination / "src" / name
            module.parent.mkdir(parents=True, exist_ok=True)
            module.write_bytes(archive.read(item))
    for name in ("hooks/hook_core.py", "hooks/managed_paths.py", "mcp/http_headers.py", "session_env.py"):
        if not (destination / "src/aiteam" / name).is_file():
            raise BuildError(f"Missing packaged adapter module: {name}")


def hook_releases(materials: Path, python: Path) -> dict[str, str]:
    """Compute identifiers with the release's own installers and isolated interpreter."""
    script = ROOT / "desktop" / "hook_releases.py"
    result = subprocess.run(
        [str(python), "-I", "-B", "-X", "utf8", str(script), str(materials)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, encoding="utf-8", check=True, timeout=60,
    )
    return json.loads(result.stdout)


def _launcher(root: Path, rustc: str) -> None:
    # The compiler leaves side files next to its output, aiteam.pdb on Windows. Only the program ships.
    with tempfile.TemporaryDirectory(prefix=".launcher-", dir=root.parent) as temporary:
        program = Path(temporary) / layout.executable(root, "aiteam").name
        subprocess.run(
            [rustc, "--edition=2021", "-D", "warnings", "-C", "opt-level=2",
             str(ROOT / "desktop/launcher/main.rs"), "-o", str(program)], check=True,
        )
        for name in layout.ENTRIES:
            shutil.copy2(program, layout.executable(root, name))


def _wheel(directory: Path) -> Path:
    from hatchling.build import build_wheel

    if Path.cwd().resolve() != ROOT:
        raise BuildError(f"Run the payload build from {ROOT}")
    with (ROOT / "pyproject.toml").open("rb") as source:
        release = tomllib.load(source)["project"]["version"]
    if release != __version__:
        raise BuildError("Application and project versions differ")
    return directory / build_wheel(str(directory))


# Allow for the longest supported account, initial publication and upgrades.
# The eight-character temporary component replaces desktop or versions.
_LOCAL = "C:/Users/" + "x" * 20 + "/AppData/Local/"
_PROGRAM = _LOCAL + "Programs/AI Team OS/"
_WINDOWS_ROOTS = (_PROGRAM + "desktop/", _PROGRAM + "xxxxxxxx/", _LOCAL + "AI Team OS/payload/")
WINDOWS_PATH_BUDGET = 259 - 20 - max(map(len, _WINDOWS_ROOTS))


def check_path_lengths(payload: Path) -> None:
    """Refuse a payload with a file Windows could not write where the installer puts it."""
    paths = (path.relative_to(payload).as_posix() for path in payload.rglob("*"))
    units, longest = max((len(name.encode("utf-16-le")) // 2, name) for name in paths)
    if units > WINDOWS_PATH_BUDGET:
        raise BuildError(f"Path too long for Windows ({units} > {WINDOWS_PATH_BUDGET} UTF-16 units): {longest}")


def build(*, target: str, build_id: str, assets: Path, dashboard: Path, output: Path,
          rustc: str = "rustc") -> Path:
    """No network during assembly. Publish the payload only after validating its contents."""
    if not layout.valid_build_id(build_id):
        raise BuildError(f"Invalid build ID: {build_id}")
    require_native_target(target)
    output = output.absolute()
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(ROOT):
        raise BuildError(f"Choose a new payload directory outside the checkout: {output}")
    hashes = checked_dashboard(dashboard, ROOT / "plugin/dashboard-dist")
    python_version, cpython = cpython_asset(target)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-desktop-", dir=output.parent) as temp:
        stage = Path(temp) / "payload"
        wheel = _wheel(Path(temp))
        version = assemble(
            target=target, build_id=build_id, cpython_archive=assets / cpython.filename,
            application_wheel=wheel, wheel_dir=assets / "wheels", version_dir=stage / "versions" / build_id,
        )
        shutil.copytree(dashboard, version / "dashboard")
        resources.compare(resources.files(version / "dashboard"), hashes)
        _materials(wheel, version / "materials")
        _launcher(stage, rustc)
        metadata = {"schema": 1, "build_id": build_id, "target": target, "version": __version__,
                    "hook_releases": hook_releases(version / "materials", layout.interpreter(version)),
                    "python_version": python_version, "wheel_sha256": resources.digest(wheel)}
        (version / "build.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        write_resources(version)
        verify_resources(version)
        (stage / "CURRENT").write_text(build_id + "\n", encoding="utf-8")
        layout.check_version(layout.selected_version(stage))
        if target.endswith("-windows-msvc"):
            check_path_lengths(stage)
        stage.rename(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--assets", type=Path, required=True, help="Target-specific directory from bundle prepare")
    parser.add_argument("--dashboard", type=Path, default=ROOT / "dashboard/dist")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rustc", default=os.environ.get("RUSTC") or "rustc")
    try:
        print(build(**vars(parser.parse_args())))
    except (BuildError, ValueError, OSError, layout.PackageError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
