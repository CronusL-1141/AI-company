"""Verify a final desktop installer and retain the verified files for subsequent checks."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from aiteam.desktop import layout, resources
from desktop.bundle.assets import ROOT
from desktop.packaging import TARGETS

from .media import AuditError, Shell, extract, regular_tree
from .payload import Release, require_native, verify_payload

_SUFFIXES = {"dmg": ".dmg", "nsis": "-setup.exe", "deb": ".deb", "rpm": ".rpm"}


@dataclass(frozen=True)
class InstallerAudit:
    kind: str
    target: str
    build_id: str
    version: str
    installer_bytes: int
    unpacked_bytes: int
    application: Path
    payload: Path
    inspection: str


def verify(
    *, installer: Path, target: str, build_id: str, version: str, dashboard: Path, output: Path,
    seven_zip: str = "7z", installed_root: Path | None = None,
) -> InstallerAudit:
    """Inspect a final installer and write only a complete, verified extraction."""
    native = TARGETS.get(target)
    if native is None:
        raise AuditError(f"Unsupported installer target: {target}")
    kind = next((kind for kind, suffix in _SUFFIXES.items() if installer.name.lower().endswith(suffix)), None)
    if kind not in native.formats:
        raise AuditError(f"Unsupported installer filename for {target}: {installer.name}")
    if not layout.valid_build_id(build_id):
        raise AuditError(f"Invalid release build ID: {build_id}")
    if not installer.is_file() or installer.is_symlink():
        raise AuditError(f"Expected a regular installer file: {installer}")
    if output.exists() or output.is_symlink():
        raise AuditError(f"Choose a new temporary output directory: {output}")

    output = output.resolve()
    installer = installer.resolve()
    dashboard = dashboard.absolute()
    if output.is_relative_to(ROOT) or output.is_relative_to(dashboard.resolve()):
        raise AuditError("Output must be outside the checkout and approved Dashboard")
    regular_tree(dashboard)
    if installed_root is not None:
        if kind != "nsis" or installed_root.is_symlink():
            raise AuditError("An isolated installed root is supported only for NSIS")
        installed_root = installed_root.resolve(strict=True)
        if not installed_root.is_relative_to(output.parent) or installed_root == output.parent:
            raise AuditError("The isolated install and audit output must share a temporary parent")
        if output.is_relative_to(installed_root):
            raise AuditError("The audit output must be separate from the isolated installed root")
    release = Release(target, build_id, version, native.binary_arch)

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".verify-installer-", dir=output.parent) as temporary:
        work = Path(temporary)
        stage = work / "unpacked"
        application, resource_dir = extract(
            kind, installer, stage, work, Shell.from_checkout(), version, seven_zip, installed_root,
        )
        files = regular_tree(stage)
        require_native(stage / application, release, executable=True)
        license_path = resource_dir / "licenses/Lucide.txt"
        original_license = ROOT / "desktop/shell/icons/LICENSE-Lucide.txt"
        if license_path not in files or resources.digest(stage / license_path) != resources.digest(original_license):
            raise AuditError("Missing or changed bundled icon license")
        payload = resource_dir / "payload"
        verify_payload(stage / payload, release, dashboard, work)
        if output.exists() or output.is_symlink():
            raise AuditError(f"Output directory appeared during validation: {output}")
        stage.rename(output)
    return InstallerAudit(
        kind, target, build_id, version, installer.stat().st_size, sum(files.values()),
        output / application, output / payload, "isolated-install" if installed_root is not None else "extracted",
    )
