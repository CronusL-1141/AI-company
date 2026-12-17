"""Compare the unpacked runtime and resources with the selected release."""

from __future__ import annotations

import re
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path

from aiteam.desktop import layout, resources
from desktop.build import checked_dashboard, material_inputs
from desktop.bundle.assembly import WINDOWS_MODULE_PATH
from desktop.bundle.assets import APP_NAME, ROOT, cpython_asset
from desktop.packaging.payload import native_arch

from .media import AuditError, reader_environment, regular_tree


@dataclass(frozen=True)
class Release:
    target: str
    build_id: str
    version: str
    binary_arch: tuple[str, int]

    @property
    def windows(self) -> bool:
        return self.binary_arch[0] == "PE"


def require_native(path: Path, release: Release, *, executable: bool = False) -> None:
    architecture = native_arch(path) if path.is_file() else None
    if architecture != release.binary_arch:
        raise AuditError(f"Wrong architecture for {path.name}: expected {release.target}, got {architecture}")
    if executable and not release.windows and not path.stat().st_mode & 0o111:
        raise AuditError(f"Missing execute permission for {path.name}")


def _build(root: Path, release: Release, python_version: str) -> Path:
    version = layout.selected_version(root)
    if version.name != release.build_id:
        raise AuditError(f"CURRENT selects {version.name}, expected build {release.build_id}")
    if (root / "PREVIOUS").exists() or set(version.parent.iterdir()) != {version}:
        raise AuditError("Installer payload must contain only the selected build")
    metadata = layout.read_object(version / "build.json")
    expected = {
        "schema": 1, "build_id": release.build_id, "version": release.version,
        "target": release.target, "python_version": python_version,
    }
    for key, value in expected.items():
        if type(metadata.get(key)) is not type(value) or metadata[key] != value:
            raise AuditError(f"build.json {key}: expected {value!r}, got {metadata.get(key)!r}")
    hooks = metadata.get("hook_releases")
    if not isinstance(hooks, dict) or set(hooks) != {"cc", "codex"} or not all(
        isinstance(value, str) and value for value in hooks.values()
    ):
        raise AuditError("build.json must describe both packaged hook releases")
    return version


@dataclass(frozen=True)
class PythonLayout:
    executable: str
    shared_library: str
    version_header: str
    standard_library: str
    extension_pattern: str


_PYTHON_LAYOUTS = {
    "PE": PythonLayout("python.exe", "python312.dll", "include/patchlevel.h", "Lib", "DLLs/{module}.pyd"),
    "Mach-O": PythonLayout(
        "bin/python3.12", "lib/libpython3.12.dylib", "include/python3.12/patchlevel.h",
        "lib/python3.12", "lib/python3.12/lib-dynload/{module}.*.so",
    ),
    "ELF": PythonLayout(
        "bin/python3.12", "lib/libpython3.12.so.1.0", "include/python3.12/patchlevel.h",
        "lib/python3.12", "lib/python3.12/lib-dynload/{module}.*.so",
    ),
}


def _registered_builtin(standard: Path, name: str) -> bool:
    """The standalone POSIX builds can link a module directly into libpython."""
    configurations = list(standard.glob("config-3.12-*/config.c"))
    if len(configurations) != 1:
        return False
    source = configurations[0].read_text(encoding="utf-8")
    table = re.search(r"struct\s+_inittab\s+_PyImport_Inittab\[\]\s*=\s*\{(.*?)^\};", source, re.M | re.S)
    if not table:
        return False
    entry = r'^\s*\{"' + re.escape(name) + r'",\s*PyInit_' + re.escape(name) + r'\},\s*$'
    return len(re.findall(entry, table[1], re.M)) == 1


def _runtime(root: Path, release: Release, python_version: str) -> Path:
    model = _PYTHON_LAYOUTS[release.binary_arch[0]]
    require_native(root / model.executable, release, executable=True)
    require_native(root / model.shared_library, release)
    header = (root / model.version_header).read_text(encoding="utf-8")
    declared = re.search(r'^\s*#define\s+PY_VERSION\s+"([^"]+)"', header, re.MULTILINE)
    if declared is None or declared[1] != python_version:
        raise AuditError(f"Bundled CPython header does not report version {python_version}")

    standard = root / model.standard_library
    for name in ("ssl.py", "sqlite3/__init__.py"):
        if not (standard / name).is_file():
            raise AuditError(f"Missing bundled Python standard library file: {name}")
    for name in ("_ssl", "_sqlite3"):
        extensions = list(root.glob(model.extension_pattern.format(module=name)))
        if not extensions and not release.windows and _registered_builtin(standard, name):
            continue
        if len(extensions) != 1:
            raise AuditError(f"Expected one bundled extension for {name}, found {len(extensions)}")
        require_native(extensions[0], release)
    if release.windows and (root / "python312._pth").read_text(encoding="ascii") != WINDOWS_MODULE_PATH:
        raise AuditError("Bundled Windows Python has an unexpected module search path")

    _check_runtime_architectures(root, release)
    return standard / "site-packages"


def _check_runtime_architectures(root: Path, release: Release) -> None:
    for name in regular_tree(root):
        # pip includes foreign executable files as templates. It does not load them as machine code.
        if name.parent.parts[-3:] == ("pip", "_vendor", "distlib") and name.suffix == ".exe":
            continue
        architecture = native_arch(root / name)
        binary_suffix = name.suffix in {".so", ".dylib", ".dll", ".pyd", ".exe"} or ".so." in name.name
        if (architecture is not None or binary_suffix) and architecture != release.binary_arch:
            raise AuditError(f"Wrong architecture for Python/{name}: expected {release.target}, got {architecture}")


def _same_version(wheel: str | None, release: str) -> bool:
    """Build backends write the project's own notation or the canonical one: 1.19.0-beta.1 or 1.19.0b1."""
    # Release manifest commands can import the auditor before build dependencies are installed.
    from packaging.version import InvalidVersion, Version

    try:
        return Version(wheel or "") == Version(release)
    except InvalidVersion:
        return False


def _application_metadata(site: Path, release: Release) -> None:
    metadata_files = list(site.glob("ai_team_os-*.dist-info/METADATA"))
    if len(metadata_files) != 1:
        raise AuditError(f"Expected one installed {APP_NAME} wheel, found {len(metadata_files)}")
    metadata = BytesParser().parsebytes(metadata_files[0].read_bytes(), headersonly=True)
    reported = metadata.get("Version")
    if metadata.get("Name") != APP_NAME or not _same_version(reported, release.version):
        raise AuditError(f"Bundled {APP_NAME} wheel must report version {release.version}, got {reported}")
    for path in ("aiteam/__main__.py", "aiteam/desktop/host.py", "aiteam/mcp/entry.py"):
        if not (site / path).is_file():
            raise AuditError(f"Missing installed application entry: {path}")


def _materials(directory: Path, site: Path, work: Path) -> None:
    tracked = material_inputs(env=reader_environment(work))
    if not tracked:
        raise AuditError("No tracked adapter materials in the release checkout")
    expected = {}
    for name in tracked:
        source = ROOT / name
        if not source.is_file() or source.is_symlink():
            raise AuditError(f"Invalid checkout material: {name}")
        expected[name.as_posix()] = resources.digest(source)
    expected.update({
        f"src/aiteam/{name}": digest for name, digest in resources.files(site / "aiteam").items()
        if name.endswith(".py")
    })
    resources.compare(resources.files(directory), expected)


def verify_payload(
    root: Path, release: Release, approved_dashboard: Path, work: Path,
) -> None:
    python_version, _ = cpython_asset(release.target)
    version = _build(root, release, python_version)
    for name in layout.ENTRIES:
        require_native(root / (name + ".exe" if release.windows else name), release, executable=True)
    site = _runtime(version / "python", release, python_version)
    _application_metadata(site, release)
    checked_dashboard(version / "dashboard", approved_dashboard)
    resources.verify_resources(version)
    _materials(version / "materials", site, work)
