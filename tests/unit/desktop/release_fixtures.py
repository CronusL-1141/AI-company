"""Create candidate batches with real payload receipts and small, inert installer bytes."""

from pathlib import Path

from unit.desktop.update_payload import make_payload

from aiteam.desktop.downloads import INSTALLERS, TARGETS
from desktop.release import manifest

REVISION = "0a" * 20


def jobs(root: Path, version: str, *, signing: str = "none") -> tuple[Path, manifest.Build]:
    inputs = root / "from-jobs"
    inputs.mkdir(parents=True)
    build = manifest.Build(version, REVISION, signing, "a" * 64)
    for target in TARGETS:
        folder = inputs / ("desktop-" + target)
        folder.mkdir()
        payload = make_payload(root / target, target=target, version=version, build_id=build.build_id(target))
        manifest.record_package(folder, target, build, payload)
        for index, spec in enumerate(s for s in INSTALLERS if s.target == target):
            installer = root / ("test-" + spec.key)
            installer.write_bytes((version + target + spec.kind).encode())
            manifest.record(folder, spec, build, installer, unpacked_bytes=500 + index)
    return inputs, build


def candidate(root: Path, version: str) -> Path:
    inputs, build = jobs(root, version)
    directory = root / "candidate"
    manifest.collect(inputs, directory, build)
    return directory
