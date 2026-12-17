"""The download page and the native updater must always see the same candidate."""

import hashlib
import json
from pathlib import Path

import pytest
from unit.desktop.release_fixtures import candidate

from aiteam.desktop.downloads import INSTALLERS, MANIFEST, TARGETS, package_filename
from desktop.release import feeds

BETA = "1.19.0-beta.12"
MINIMUM = "1.19.0-beta.1"
STAMP = "2026-12-20T18:00:00Z"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("version", [BETA, "1.19.0"])
def test_channel_files_are_generated_from_the_same_frozen_nine_files(tmp_path, version):
    build = candidate(tmp_path, version)
    output = tmp_path / "feeds"
    feeds.prepare(build, output, minimum_installer=MINIMUM, notes="修复安装问题。", published_at=STAMP)
    expected = {"rehearsal.json", "beta.json"}
    if version != BETA:
        expected.add("stable.json")
    assert {f.name for f in output.iterdir()} == expected
    raw, = {p.read_bytes() for p in output.iterdir()}
    frozen = json.loads((build / MANIFEST).read_bytes())
    decoded = json.loads(raw)
    assert decoded == {
        "schema": 1, "version": version, "published_at": STAMP, "minimum_installer": MINIMUM,
        "schema_generation": frozen["schema_generation"], "notes": "修复安装问题。",
        "installers": {spec.key: {
            "file": spec.filename(version), "bytes": (build / spec.filename(version)).stat().st_size,
            "sha256": sha(build / spec.filename(version)),
        } for spec in INSTALLERS},
        "packages": frozen["packages"],
    }
    for target in TARGETS:
        entry = decoded["packages"][target]
        assert set(entry) == {"file", "bytes", "sha256", "unpacked_bytes", "build_id"}
        assert entry["file"] == package_filename(version, target)
        assert entry["sha256"] == sha(build / entry["file"])
    assert len(decoded["packages"]["x86_64-pc-windows-msvc"]["build_id"]) == 8
    assert feeds.verify_candidate(build, raw) == decoded
    with pytest.raises(ValueError):
        feeds.prepare(build, output, minimum_installer=MINIMUM, notes="不能覆盖")


@pytest.mark.parametrize("minimum", ["1.19.0-beta.13", "1.19.0", "../min"])
def test_invalid_minimum_installer_leaves_no_pending_feed(tmp_path, minimum):
    path = tmp_path / "feeds"
    with pytest.raises(ValueError):
        feeds.prepare(candidate(tmp_path, BETA), path, minimum_installer=minimum, notes="")
    assert not path.exists()


def test_feed_cannot_rebind_a_valid_version_to_another_program(tmp_path):
    build = candidate(tmp_path, BETA)
    path = tmp_path / "feeds"
    feeds.prepare(build, path, minimum_installer=MINIMUM, notes="demo")
    data = json.loads((path / "beta.json").read_bytes())
    data["packages"][TARGETS[0]]["build_id"] = "other"
    with pytest.raises(ValueError):
        feeds.verify_candidate(build, json.dumps(data).encode())
    next(build.glob("*.tar.xz")).write_bytes(b"wrong")
    with pytest.raises(ValueError):
        feeds.verify_candidate(build, (path / "beta.json").read_bytes())


@pytest.fixture
def beta_document(tmp_path):
    build = candidate(tmp_path, BETA)
    output = tmp_path / "output"
    feeds.prepare(build, output, minimum_installer=MINIMUM, notes="Preview", published_at=STAMP)
    return json.loads((output / "rehearsal.json").read_bytes())


@pytest.mark.parametrize("field,value", [
    ("published_at", "2026-12-20Z"), ("published_at", "2026-12-20T18:00:00+02:00Z"),
    ("published_at", "2026-02-30T00:00:00Z"), ("published_at", "2026-12-20 18:00:00Z"),
    ("schema_generation", True), ("schema", True), ("installers", []), ("packages", {}),
    ("unknown", "file"), ("version", "../1.19.0-beta.1"), ("minimum_installer", 0),
])
def test_invalid_manifests_cannot_select_or_delete_any_files(beta_document, field, value):
    beta_document[field] = value
    with pytest.raises(ValueError):
        feeds.decode(json.dumps(beta_document).encode())


@pytest.mark.parametrize("field,value", [
    ("build_id", ".."), ("bytes", False), ("unpacked_bytes", -1), ("file", "../file"),
    ("file", "https://example.org/other.tar.xz"), ("sha256", "f" * 63), ("url", "/other"),
])
def test_invalid_program_fields_are_rejected(beta_document, field, value):
    beta_document["packages"][TARGETS[0]][field] = value
    with pytest.raises(ValueError):
        feeds.decode(json.dumps(beta_document).encode())


def test_duplicate_keys_and_oversize_feeds_are_rejected(beta_document):
    raw = json.dumps(beta_document).encode()
    with pytest.raises(ValueError, match="Duplicate"):
        feeds.decode(b'{"schema":1,' + raw[1:])
    with pytest.raises(ValueError, match="too large"):
        feeds.decode(raw + b" " * (1024 * 1024))
