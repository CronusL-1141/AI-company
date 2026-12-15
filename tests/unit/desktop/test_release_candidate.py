"""Only the same five tested installers may be handed to an approved desktop release."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from aiteam import __version__
from aiteam.desktop.downloads import CHECKSUMS, INSTALLERS, MANIFEST, names
from desktop.packaging import TARGETS
from desktop.release import evidence, manifest

REVISION = "0a" * 20


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def batch(tmp_path):
    inputs = tmp_path / "from-jobs"
    inputs.mkdir()
    build = manifest.Build(__version__, REVISION, "none", "a" * 64)
    for code, target in TARGETS.items():
        folder = inputs / ("desktop-" + code)
        folder.mkdir()
        for index, kind in enumerate(target.formats):
            spec = next(item for item in INSTALLERS if item.target == code and item.kind == kind)
            installer = tmp_path / ("test-" + spec.key)
            installer.write_bytes((code + kind).encode())
            manifest.record(folder, spec, build, installer, unpacked_bytes=500 + index)
    return inputs, build


def complete(batch, tmp_path):
    root, build = batch
    output = tmp_path / "candidates"
    manifest.collect(root, output, build)
    return output


def approval(output):
    return {
        "tag": "v" + __version__,
        "run_id": 142,
        "manifest_sha256": digest(output / MANIFEST),
        "proofs": {item.key: {
            "system": "isolated " + item.target,
            "evidence": "sample/" + item.key,
            "previous": "v1.17.1",
            "restart_and_trust": "New sessions and explicit host trust",
            "passed": sorted(evidence.CHECKS),
        } for item in INSTALLERS},
    }


def test_native_targets_and_public_installers_match_exactly(batch, tmp_path):
    assert {(item.target, item.kind) for item in INSTALLERS} == {
        (target, kind) for target, config in TARGETS.items() for kind in config.formats
    }
    output = complete(batch, tmp_path)
    assert sorted(p.name for p in output.iterdir()) == sorted(names(__version__))
    content = json.loads((output / MANIFEST).read_text())
    assert len(content["installers"]) == 5 and content["revision"] == REVISION
    assert content["signing"] == "none" and content["dashboard_sha256"] == "a" * 64
    for entry in content["installers"]:
        file = output / entry["filename"]
        assert entry["sha256"] == digest(file)
        assert entry["installer_bytes"] == file.stat().st_size and entry["unpacked_bytes"] >= 500
        assert entry["build_id"] == batch[1].build_id(entry["target"])
    assert len((output / CHECKSUMS).read_text().splitlines()) == 6
    other = tmp_path / "repeat"
    manifest.collect(batch[0], other, batch[1])
    assert {path.name: digest(path) for path in other.iterdir()} == {p.name: digest(p) for p in output.iterdir()}
    evidence.verify(output, approval(output), revision=REVISION, tag="v" + __version__)


def test_installer_job_rechecks_the_entire_target_before_using_one_file(batch):
    from desktop.release.package_input import select

    root, build = batch
    folder = root / "desktop-x86_64-unknown-linux-gnu"
    assert select(folder, "linux-deb", build).suffix == ".deb"
    with pytest.raises(ValueError):
        select(folder, "windows-x64", build)
    next(folder.glob("*.rpm")).write_bytes(b"changed")
    with pytest.raises(ValueError):
        select(folder, "linux-deb", build)


@pytest.mark.parametrize("defect", ["missing", "changed", "extra", "replaced", "other-sha", "other-dashboard",
                                    "other-version", "other-build", "signature", "zero-size", "traversal"])
def test_refuse_incomplete_mixed_or_damaged_candidates(batch, tmp_path, defect):
    folder = batch[0] / "desktop-x86_64-unknown-linux-gnu"
    installer = next(folder.glob("*.rpm"))
    receipt = folder / "linux-rpm.json"
    if defect == "missing":
        installer.unlink()
    elif defect == "changed":
        installer.write_bytes(b"replaced")
    elif defect == "extra":
        (folder / "other.rpm").write_bytes(b"other")
    elif defect == "replaced":
        other = tmp_path / "moved"
        installer.rename(other)
        try:
            installer.symlink_to(other)
        except OSError:
            pytest.skip("symlinks unavailable")
    else:
        fields = {
            "other-sha": ("revision", "5" * 40),
            "other-dashboard": ("dashboard_sha256", "b" * 64),
            "other-version": ("version", "1.2.3"),
            "other-build": ("build_id", "another"),
            "signature": ("signing", "release"),
            "zero-size": ("unpacked_bytes", 0),
            "traversal": ("filename", "../other"),
        }
        field, value = fields[defect]
        payload = json.loads(receipt.read_text())
        payload[field] = value
        receipt.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        complete(batch, tmp_path)
    assert not (tmp_path / "candidates").exists()


@pytest.mark.parametrize("defect", ["role", "pending", "prior", "proof", "trust", "sha", "tag", "run", "manifest"])
def test_release_requires_actual_platform_evidence_for_the_exact_candidate(batch, tmp_path, defect):
    output = complete(batch, tmp_path)
    record = approval(output)
    windows = record["proofs"]["windows-x64"]
    revision = REVISION
    if defect == "role":
        del record["proofs"]["linux-rpm"]
    elif defect == "pending":
        windows["passed"].remove("terminal")
    elif defect == "prior":
        windows["previous"] = "candidate-a"
    elif defect == "proof":
        windows["evidence"] = ""
    elif defect == "trust":
        windows["restart_and_trust"] = " "
    elif defect == "sha":
        revision = "e" * 40
    elif defect == "tag":
        record["tag"] = "v1.2.3"
    elif defect == "run":
        record["run_id"] = True
    elif defect == "manifest":
        record["manifest_sha256"] = "8" * 64
    with pytest.raises(ValueError):
        evidence.verify(output, record, revision=revision, tag="v" + __version__)


@pytest.mark.parametrize("item", ["macos-arm64", "windows-x64", "linux-rpm", CHECKSUMS, MANIFEST])
def test_release_readback_is_independent_and_checks_final_bytes(batch, tmp_path, item):
    output = complete(batch, tmp_path)
    record = approval(output)
    downloaded = tmp_path / "readback"
    shutil.copytree(output, downloaded)
    spec = next((entry for entry in INSTALLERS if entry.key == item), None)
    target = downloaded / (spec.filename(__version__) if spec else item)
    target.write_bytes(target.read_bytes() + b"X")
    with pytest.raises(ValueError):
        evidence.verify(downloaded, record, revision=REVISION, tag="v" + __version__)


@pytest.mark.parametrize("condition", ["ready", "pr", "failed", "wrong-commit", "unrelated", "source", "readback"])
def test_release_job_only_downloads_an_explicitly_selected_successful_run(batch, tmp_path, monkeypatch, condition):
    from desktop.release import github

    candidate = complete(batch, tmp_path)
    record = approval(candidate)
    tag = record["tag"]
    calls = []
    report = {"headSha": REVISION, "conclusion": "success", "event": "push", "workflowName": "AI Team OS CI"}
    if condition == "pr":
        report["event"] = "pull_request"
    if condition == "failed":
        report["conclusion"] = "failure"
    if condition == "wrong-commit":
        report["headSha"] = "a" * 40
    if condition == "unrelated":
        record["tag"] = "v0.0.1"

    def run(command, **options):
        assert command[0] == "gh" and "--repo" in command and options["check"]
        calls.append(command[1:3])
        if command[1:3] == ["run", "view"]:
            assert command[3] == "142"
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(report))
        assert command[1:3] in (["run", "download"], ["release", "download"])
        shutil.copytree(candidate, Path(command[command.index("--dir") + 1]))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(github.subprocess, "run", run)
    raw = "" if condition == "source" else json.dumps(record)
    args = {"raw": raw, "tag": tag, "revision": REVISION, "repo": "org/project", "output": tmp_path / "release"}
    if condition in {"source", "unrelated"}:
        assert not github.download(**args) and not calls
    elif condition == "ready":
        assert github.download(**args)
        assert calls == [["run", "view"], ["run", "download"]]
    elif condition == "readback":
        assert github.download(**args, readback=True)
        assert calls == [["release", "download"]]
    else:
        with pytest.raises(ValueError):
            github.download(**args)
        assert calls == [["run", "view"]]
