"""Exercise the native job boundaries without a runner, real system service or host CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from unit.desktop.update_payload import make_payload

from aiteam import __version__
from aiteam.desktop.downloads import INSTALLERS, package_filename
from desktop.packaging import TARGETS
from desktop.release import manifest

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _matrices(target):
    step = next(s for s in workflow("desktop.yml")["jobs"]["dashboard"]["steps"] if s.get("id") == "platforms")
    assert step["env"]["TARGET"] == "${{ inputs.target || 'all' }}"
    assert step["run"] == 'python3 desktop/release/matrix.py >> "$GITHUB_OUTPUT"'
    return subprocess.run(
        [sys.executable, "-I", "desktop/release/matrix.py"], cwd=ROOT, env={**os.environ, "TARGET": target},
        capture_output=True, text=True, timeout=10,
    )


def _selected(target):
    result = _matrices(target)
    assert result.returncode == 0, result.stderr
    return {name: json.loads(value) for name, value in (row.split("=", 1) for row in result.stdout.splitlines())}


def test_desktop_dispatch_filters_both_matrices_before_scheduling():
    desktop = workflow("desktop.yml")
    triggers = desktop.get("on", desktop.get(True))
    choice = triggers["workflow_dispatch"]["inputs"]["target"]
    assert choice["type"] == "choice" and choice["default"] == "all"
    assert set(choice["options"]) == {"all", *TARGETS}
    assert "target" not in triggers["workflow_call"]["inputs"]
    jobs = desktop["jobs"]
    for name in ("native", "install"):
        assert jobs["dashboard"]["outputs"][name] == f"${{{{ steps.platforms.outputs.{name} }}}}"
        assert jobs[name]["strategy"]["matrix"]["include"] == f"${{{{ fromJSON(needs.dashboard.outputs.{name}) }}}}"
    assert jobs["install"]["if"] == "needs.dashboard.outputs.install != '[]'"
    assert jobs["collect"]["if"] == "inputs.target == '' || inputs.target == 'all'"
    all_jobs = _selected("all")
    for target in TARGETS:
        selected = _selected(target)
        assert selected["native"] == [item for item in all_jobs["native"] if item["target"] == target]
        assert selected["install"] == [item for item in all_jobs["install"] if item["target"] == target]
        assert {item["key"] for item in selected["install"]} == {
            item.key for item in INSTALLERS if item.target == target and item.kind != "dmg"
        }
    assert _matrices("unknown").returncode != 0


def test_desktop_jobs_inherit_the_single_full_gate_and_build_one_dashboard():
    entry = workflow("ci.yml")["jobs"]
    assert "desktop" not in entry
    assert entry["full"]["uses"] == "./.github/workflows/ci-full.yml"
    assert "github.event.repository.private" in entry["full"]["if"]
    job = workflow("ci-full.yml")["jobs"]["desktop"]
    assert job == {"uses": "./.github/workflows/desktop.yml"}
    desktop = workflow("desktop.yml")
    assert desktop["permissions"] == {"contents": "read"}
    assert set(desktop.get("on", desktop.get(True))) == {"workflow_call", "workflow_dispatch"}
    jobs = desktop["jobs"]
    assert jobs["native"]["needs"] == "dashboard"
    assert set(jobs["collect"]["needs"]) == {"native", "install"}
    assert set(jobs["install"]["needs"]) == {"dashboard", "native"}
    matrices = _selected("all")
    systems = matrices["install"]
    assert {job["key"] for job in systems} == {"linux-deb", "linux-rpm", "windows-x64"}
    assert all(job["runner"] in ("windows-2025", "ubuntu-22.04") for job in systems)
    assert jobs["install"]["strategy"]["fail-fast"] is False
    assert jobs["native"]["strategy"]["fail-fast"] is False
    jobs_by_target = {item["target"]: item["runner"] for item in matrices["native"]}
    assert jobs_by_target == {
        "aarch64-apple-darwin": "macos-15", "x86_64-apple-darwin": "macos-15-intel",
        "x86_64-pc-windows-msvc": "windows-2025", "x86_64-unknown-linux-gnu": "ubuntu-22.04",
    }
    assert set(jobs_by_target) == set(TARGETS)
    content = (WORKFLOWS / "desktop.yml").read_text()
    assert content.count("npm run build") == 1 and "check_dashboard_dist.py" in content
    assert "desktop.release.package_input" in content
    assert all(name not in content for name in ("desktop.release.publish", "R2_", "AITEAM_DESKTOP_INVITE"))
    assert "desktop.installer_check" in content or "desktop.release.native" in content
    assert "gh release" not in content and "git push" not in content and "secrets: inherit" not in content
    assert "github.event_name == 'workflow_dispatch'" in jobs["native"]["if"]
    assert "github.event.repository.default_branch" in jobs["native"]["if"]
    assert "inputs.signing" in jobs["native"]["environment"]
    for step in jobs["native"]["steps"]:
        if any(name.startswith("AITEAM_SIGN_") for name in step.get("env", {})):
            assert "desktop.packaging" in step["run"] and "signing" in step["run"]


def test_tag_job_checks_the_selected_candidate_then_reads_back_final_assets():
    job = workflow("release.yml")["jobs"]["release"]
    assert job["permissions"] == {"contents": "write", "actions": "read"}
    commands = [step.get("run", "") for step in job["steps"]]
    select, readback = [i for i, text in enumerate(commands) if "desktop.release.github" in text]
    create = next(i for i, text in enumerate(commands) if "gh release create" in text)
    assert select < create < readback < len(commands) - 1
    assert "--verify-tag" in commands[create] and "--readback" in commands[readback]
    assert "release upload" not in str(job) and "--clobber" not in str(job)


def test_real_package_managers_run_only_on_disposable_install_jobs():
    scripts = ROOT / "desktop/release"
    linux = (scripts / "install-linux.sh").read_text(encoding="utf-8")
    windows = (scripts / "install-windows.ps1").read_text(encoding="utf-8")
    assert "/.dockerenv" in linux and 'apt-get install' in linux and 'dnf install' in linux
    assert "dpkg --remove" in linux and "rpm --erase" in linux and "ldd " in linux
    assert "github-hosted" in windows and "RUNNER_TEMP" in windows
    assert "/S /D=" in windows and "/S _?=" in windows and "-Wait" in windows
    for source in (linux, windows):
        assert "service resident on" not in source and "desktop setup" not in source
        assert "aiteam-app" in source and "--version" in source


@pytest.mark.parametrize("defect", ["none", "changed-after", "no-test", "wrong-build", "failed-test", "missing-rpm",
                                     "different-payload"])
def test_native_job_requires_a_real_report_before_recording_the_bytes(tmp_path, monkeypatch, defect):
    from desktop.release import native

    stage = tmp_path / "stage"
    installers = stage / "installers"
    installers.mkdir(parents=True)
    build = manifest.Build(__version__, "a" * 40, "none", "d" * 64)
    target = "x86_64-unknown-linux-gnu"
    for suffix in ("deb", "rpm"):
        if suffix != "rpm" or defect != "missing-rpm":
            (installers / ("application." + suffix)).write_bytes(b"checked")
    performed = []

    def verify(**args):
        assert args["version"] == build.version and args["build_id"] == build.build_id(target)
        name = args["installer"].suffix[1:]
        payload = make_payload(stage / "verified" / name, target=target, version=build.version,
                               build_id=build.build_id(target))
        if name == "rpm" and defect == "different-payload":
            (payload / "aiteam").write_bytes(b"different launcher")
        return SimpleNamespace(kind=name, payload=payload,
                               build_id="stale" if defect == "wrong-build" else args["build_id"],
                               target=target, version=build.version, unpacked_bytes=1024)

    def run(args, **options):
        assert options["check"] and "tests/integration/test_packaged_desktop.py" in args
        assert "tests/integration/test_desktop_released_install.py" in args
        assert "tests/integration/test_desktop_profile_settings.py" in args
        settings = "test_installed_settings_recover_one_missing_source_and_one_offline_profile"
        assert settings in native.required_tests(target)
        env = options["env"]
        assert "AITEAM_TEST_DESKTOP_BROWSER" in env
        assert env["AITEAM_TEST_DESKTOP_LEGACY_TAG"] == "v1.18.2"
        assert "AITEAM_TEST_CODEX_BINARY" not in env
        assert "R2_SECRET_ACCESS_KEY" not in env and "AITEAM_DESKTOP_INVITE" not in env
        assert not any(name.startswith("AITEAM_SIGN_") for name in env)
        assert Path(env["AITEAM_TEST_DESKTOP_UPDATE"]) == stage / "rehearsal"
        kind = Path(env["AITEAM_TEST_DESKTOP_PAYLOAD"]).name
        performed.append(kind)
        if defect == "changed-after":
            (installers / ("application." + kind)).write_bytes(b"new")
        status = "<failure/>" if defect == "failed-test" else ""
        nodes = "" if defect == "no-test" else "".join(
            f'<testcase name="{name}">{status}</testcase>' for name in native.required_tests(target)
        )
        report = Path(args[args.index("--junitxml") + 1])
        report.write_text("<testsuites><testsuite>" + nodes + "</testsuite></testsuites>", encoding="utf-8")

    monkeypatch.setenv("AITEAM_SIGN_LINUX_FINGERPRINT", "test-only")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-only")
    monkeypatch.setenv("AITEAM_DESKTOP_INVITE", "test-only")
    monkeypatch.setenv("AITEAM_TEST_CODEX_BINARY", "disabled")
    monkeypatch.setenv("AITEAM_TEST_DESKTOP_LEGACY_TAG", "v1.18.2")
    monkeypatch.setattr(native, "verify", verify)
    monkeypatch.setattr(native.subprocess, "run", run)
    browser = tmp_path / "chromium"
    browser.touch()
    if defect != "none":
        with pytest.raises(ValueError):
            native.audit(stage, target, build, browser=browser)
        assert not (stage / "tested").exists()
        return
    native.audit(stage, target, build, browser=browser)
    assert performed == ["deb", "rpm"]
    assert [p.name for p in (stage / "tested").glob("*.tar.xz")] == [package_filename(build.version, target)]
    for item in INSTALLERS:
        if item.target == target:
            assert (stage / "tested" / item.filename(build.version)).read_bytes() == b"checked"
