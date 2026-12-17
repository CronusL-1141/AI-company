"""Prepare one native job and qualify every installer from its final bytes."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

from aiteam.desktop.downloads import INSTALLERS, MANIFEST, Installer
from aiteam.desktop.resources import compare, digest, files
from desktop import build
from desktop.bundle.assets import ROOT
from desktop.installer_check import verify
from desktop.packaging import TARGETS

from . import manifest

_DASHBOARD = ROOT / "dashboard/dist"


def required_tests(target: str) -> set[str]:
    checks = {
        "test_four_entry_points_share_one_persistent_task",
        "test_installed_wall_delivers_each_change_to_both_views",
        "test_installed_settings_recover_one_missing_source_and_one_offline_profile",
        "test_both_adapters_use_the_installed_commands_and_preserve_unselected_accounts",
        "test_update_and_restore_real_programs_with_one_service_and_two_registered_roots",
        "test_installation_medium_finishes_program_removal_and_can_reinstall",
        "test_program_switches_to_the_verified_source_interpreter_and_back",
        "test_released_claude_install_connects_only_selected_root_and_restores_source",
    }
    if TARGETS[target].system != "Windows":
        checks.add("test_resident_foreground_uses_installed_database_through_restart_and_pause")
        checks.add("test_released_codex_http_install_connects_and_restores_previous_registrations")
    return checks


def check_report(report: Path, target: str) -> None:
    if not report.is_file():
        raise ValueError("Installer smoke tests did not produce a report")
    passed = {case.get("name") for case in ElementTree.parse(report).iter("testcase")
              if not any(case.find(status) is not None for status in ("skipped", "failure", "error"))}
    missing = required_tests(target) - passed
    if missing:
        raise ValueError(f"Missing successful desktop checks: {sorted(missing)}")


def _test_installation(spec: Installer, payload: Path, stage: Path, browser: Path) -> None:
    report = stage / f"{spec.kind}-checks.xml"
    if not browser.is_file() or report.exists():
        raise ValueError("A browser and a fresh test report path are required")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("AITEAM_", "APPLE_", "TAURI_SIGNING_", "R2_", "CLAUDE_", "CODEX_"))}
    env.update(PYTHONPATH="src", AITEAM_TEST_DESKTOP_PAYLOAD=str(payload), AITEAM_TEST_DESKTOP_FORMAT=spec.kind,
               AITEAM_TEST_DESKTOP_UPDATE=str(stage / "rehearsal"), AITEAM_TEST_DESKTOP_BROWSER=str(browser))
    if legacy := os.getenv("AITEAM_TEST_DESKTOP_LEGACY_TAG"):
        env["AITEAM_TEST_DESKTOP_LEGACY_TAG"] = legacy
    if TARGETS[spec.target].system == "Darwin":
        env["AITEAM_TEST_INSTALLED_WEBKIT"] = "1"
    command = [sys.executable, "-m", "pytest", "tests/integration/test_packaged_desktop.py",
               "tests/integration/test_desktop_released_install.py",
               "tests/integration/test_desktop_profile_settings.py", "-v", "-rs", "-s",
               "-o", "hard_timeout=1200", "--junitxml", str(report)]
    subprocess.run(command, check=True, env=env, cwd=ROOT)
    check_report(report, spec.target)


def _artifact(stage: Path, spec: Installer) -> Path:
    suffix = "-setup.exe" if spec.kind == "nsis" else "." + spec.kind
    files = list((stage / "installers").glob("*" + suffix))
    if len(files) != 1 or not files[0].is_file() or files[0].is_symlink():
        raise ValueError(f"Expected one {spec.kind} installer")
    return files[0]


def candidate_ids(identity: manifest.Build, target: str) -> dict[str, str]:
    """The payload to package, and a second build of it to rehearse an update with."""
    return {"payload": identity.build_id(target), "rehearsal": identity.build_id(target, rehearsal=True)}


def audit(stage: Path, target: str, identity: manifest.Build, *, browser: Path) -> None:
    """Publish a target only after all of its formats pass extraction and lifecycle checks."""
    selected = [spec for spec in INSTALLERS if spec.target == target]
    if not selected or (stage / "tested").exists():
        raise ValueError("Expected a new native audit directory")
    with tempfile.TemporaryDirectory(prefix=".native-", dir=stage) as folder:
        first_payload = None
        for spec in selected:
            installer = _artifact(stage, spec)
            checksum = digest(installer)
            inspected = verify(installer=installer, target=target, version=identity.version,
                               build_id=identity.build_id(target), dashboard=_DASHBOARD,
                               output=stage / ("unpacked-" + spec.kind))
            if (inspected.kind, inspected.version, inspected.target, inspected.build_id) != (
                spec.kind, identity.version, target, identity.build_id(target)
            ):
                raise ValueError("The installer inspection did not match the expected build")
            if first_payload is None:
                manifest.record_package(Path(folder), target, identity, inspected.payload)
                # Linux ships two installers. Compare the extracted programs before the smoke test can write to them.
                first_payload = files(inspected.payload) if len(selected) > 1 else {}
            else:
                compare(files(inspected.payload), first_payload)
            _test_installation(spec, inspected.payload, stage, browser)
            if digest(installer) != checksum:
                raise ValueError("Native installer changed during testing")
            manifest.record(Path(folder), spec, identity, installer, unpacked_bytes=inspected.unpacked_bytes)
        Path(folder).rename(stage / "tested")


def _browser() -> Path:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as api:
        return Path(api.chromium.executable_path)


def _source(signing: str) -> manifest.Build:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if os.getenv("GITHUB_SHA", revision) != revision:
        raise ValueError("The current revision differs from the selected workflow commit")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=ROOT, check=True)
    build.checked_dashboard(_DASHBOARD, ROOT / "plugin/dashboard-dist")
    return manifest.Build(manifest.checkout_version(), revision, signing, manifest.dashboard_digest(_DASHBOARD))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "audit", "collect"))
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--target", choices=tuple(TARGETS))
    parser.add_argument("--signing", choices=("none", "release"), default="none")
    options = parser.parse_args()
    identity = _source(options.signing)
    stage, target = options.stage.resolve(), options.target
    if stage.is_relative_to(ROOT):
        parser.error("Native build outputs must be outside the checkout")
    if options.action == "collect":
        output = stage / "candidate"
        manifest.collect(stage / "jobs", output, identity)
        print(f"Desktop manifest SHA-256: {digest(output / MANIFEST)}")
    elif not target:
        parser.error("Choose the native target")
    elif options.action == "prepare":
        for name, build_id in candidate_ids(identity, target).items():
            build.build(target=target, build_id=build_id, assets=stage / "assets", dashboard=_DASHBOARD,
                        output=stage / name)
    else:
        audit(stage, target, identity, browser=_browser())


if __name__ == "__main__":
    main()
