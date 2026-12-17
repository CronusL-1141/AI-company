"""Exercise desktop release transitions over independent loopback S3 and site endpoints."""

import json
from pathlib import Path

import pytest
from unit.desktop.fake_release_site import FakeReleaseSite
from unit.desktop.release_fixtures import candidate

from aiteam.desktop.downloads import INSTALLERS
from desktop.release import feeds, publish
from desktop.release.readback import Website
from desktop.release.s3 import S3, S3Error

MINIMUM = "1.19.0-beta.1"


@pytest.fixture
def site():
    with FakeReleaseSite(page_size=2) as fake:
        yield fake


@pytest.fixture
def release(site):
    with S3(site.endpoint, site.bucket, site.access_key_id, site.secret_access_key) as store:
        yield publish.Publisher(store, Website(site.invite, origin=site.origin))


def prepare(root: Path, version: str):
    folder = candidate(root / version, version)
    output = folder.parent / "feeds"
    feeds.prepare(folder, output, minimum_installer=MINIMUM, notes="测试版", published_at="2026-12-12T11:22:33Z")
    return folder, (output / "rehearsal.json").read_bytes()


def test_rehearsal_reads_back_the_nine_files_before_showing_an_offer(tmp_path, site, release):
    folder, raw = prepare(tmp_path, MINIMUM)
    release.rehearse(folder, raw)
    data = json.loads(raw)
    assert site.objects["update/rehearsal.json"] == site.objects[f"manifests/{MINIMUM}.json"] == raw
    assert "update/beta.json" not in site.objects and "update/stable.json" not in site.objects
    updates = ["update/" + item["file"] for item in data["packages"].values()]
    installers = ["installers/" + item["file"] for item in data["installers"].values()]
    uploads = [site.events.index(("PUT", f"/{site.bucket}/{key}")) for key in updates + installers]
    urls = ["/" + key for key in updates] + [f"/i/{site.invite}/{i['file']}" for i in data["installers"].values()]
    reads = [site.events.index(("GET", u)) for u in urls]
    assert max(uploads) < min(reads) <= max(reads) < site.events.index(("PUT", f"/{site.bucket}/update/rehearsal.json"))
    site.events.clear()
    release.rehearse(folder, raw)
    assert not any(method in {"PUT", "POST", "DELETE"} for method, _ in site.events)


@pytest.mark.parametrize("failure", ["bytes", "code", "redirect", "s3", "collision", "conflict"])
def test_failed_rehearsal_preserves_existing_pointers_and_never_overwrites(tmp_path, site, release, failure):
    folder, raw = prepare(tmp_path, MINIMUM)
    filename = INSTALLERS[0].filename(MINIMUM)
    object_key = f"installers/{filename}"
    path = f"/i/{site.invite}/{filename}"
    if failure == "bytes":
        site.readback[path] = b"x" * (folder / filename).stat().st_size
    elif failure == "code":
        site.errors["GET", path] = 404
    elif failure == "redirect":
        site.errors["GET", path] = 302
    elif failure == "s3":
        site.errors["PUT", f"/{site.bucket}/{object_key}"] = 403
    elif failure == "collision":
        site.objects[object_key] = b"existing"
    else:
        site.objects[f"manifests/{MINIMUM}.json"] = raw + b"\n"
    with pytest.raises((S3Error, ValueError, RuntimeError)) as raised:
        release.rehearse(folder, raw)
    private = (site.invite, site.access_key_id, site.secret_access_key)
    assert all(token not in str(raised.value) for token in private)
    assert not any(k.startswith("update/") and k.endswith(".json") for k in site.objects)
    if failure == "collision":
        assert site.objects[object_key] == b"existing"
    if failure == "conflict":
        assert site.objects[f"manifests/{MINIMUM}.json"] == raw + b"\n"


SYSTEMS = ("macos", "windows", "linux")


def publish_version(root, release, version):
    folder, body = prepare(root, version)
    release.rehearse(folder, body)
    release.promote(body, tested=SYSTEMS)
    return body


def test_beta_and_stable_have_distinct_commit_points_and_retries(tmp_path, site, release):
    beta = publish_version(tmp_path, release, MINIMUM)
    assert site.objects["update/beta.json"] == beta
    assert "update/stable.json" not in site.objects
    folder, stable = prepare(tmp_path, "1.19.0")
    release.rehearse(folder, stable)
    site.events.clear()
    release.promote(stable, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == site.objects["update/stable.json"] == stable
    writes = [path for method, path in site.events if method == "PUT"]
    assert writes == [f"/{site.bucket}/update/{channel}.json" for channel in ("stable", "beta")]
    assert site.events.index(("GET", "/update/stable.json")) < site.events.index(("PUT", writes[-1]))
    site.events.clear()
    release.promote(stable, tested=SYSTEMS)
    assert not any(method in {"PUT", "POST", "DELETE"} for method, _ in site.events)
    next_beta = publish_version(tmp_path, release, "1.20.0-beta.1")
    assert site.objects["update/beta.json"] == next_beta
    assert site.objects["update/stable.json"] == stable


@pytest.mark.parametrize("failure", ["os", "body", "archive", "site", "installer", "update", "changed", "stale"])
def test_promote_rechecks_rehearsal_and_files_before_exposing_to_users(tmp_path, release, site, failure):
    current = publish_version(tmp_path, release, MINIMUM)
    version = "1.19.0-beta.2"
    folder, raw = prepare(tmp_path, version)
    release.rehearse(folder, raw)
    tested = SYSTEMS
    if failure == "os":
        tested = ("macos", "linux", "linux")
    elif failure == "body":
        raw += b"\n"
    elif failure == "archive":
        site.objects[f"manifests/{version}.json"] = current
    elif failure == "site":
        site.readback["/update/rehearsal.json"] = current
    elif failure == "installer":
        site.errors["GET", f"/i/{site.invite}/{INSTALLERS[-1].filename(version)}"] = 404
    elif failure == "update":
        site.readback["/update/" + next(folder.glob("*.tar.xz")).name] = b"broken"
    elif failure == "changed":
        site.errors["PUT", f"/{site.bucket}/update/beta.json"] = 412
    else:
        site.objects["update/rehearsal.json"] = current
    with pytest.raises(RuntimeError):
        release.promote(raw, tested=tested)
    assert site.objects["update/beta.json"] == current
    assert "update/stable.json" not in site.objects


def test_interrupted_stable_release_retries_only_the_pending_pointer(tmp_path, release, site):
    first = publish_version(tmp_path, release, MINIMUM)
    folder, raw = prepare(tmp_path, "1.19.0")
    release.rehearse(folder, raw)
    site.errors["PUT", f"/{site.bucket}/update/beta.json"] = 412
    with pytest.raises(S3Error):
        release.promote(raw, tested=SYSTEMS)
    assert site.objects["update/stable.json"] == raw
    assert site.objects["update/beta.json"] == first
    assert not any(method == "DELETE" for method, _ in site.events)
    site.errors.clear()
    site.events.clear()
    release.promote(raw, tested=SYSTEMS)
    assert [path for method, path in site.events if method == "PUT"] == [f"/{site.bucket}/update/beta.json"]
    assert site.objects["update/beta.json"] == raw


def test_cannot_promote_an_older_release_over_a_newer_one(tmp_path, release, site):
    before = publish_version(tmp_path, release, MINIMUM)
    after = publish_version(tmp_path, release, "1.19.0-beta.2")
    site.objects["update/rehearsal.json"] = before
    with pytest.raises(publish.PublicationError):
        release.promote(before, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == after


def test_rollback_uses_the_archived_bytes_only_for_beta(tmp_path, release, site):
    stable = publish_version(tmp_path, release, "1.19.0")
    after = publish_version(tmp_path, release, "1.20.0-beta.1")
    release.rollback("1.19.0")
    assert site.objects["update/beta.json"] == stable
    assert site.objects["update/stable.json"] == stable
    assert site.objects["update/rehearsal.json"] == after
    site.events.clear()
    release.rollback("1.19.0")
    assert not any(method in {"PUT", "POST", "DELETE"} for method, _ in site.events)
    with pytest.raises(publish.PublicationError):
        release.rollback("1.20.0-beta.1")


@pytest.mark.parametrize("failure", ["archive", "missing", "files", "traversal"])
def test_rollback_never_offers_a_damaged_or_misnamed_archive(tmp_path, release, site, failure):
    publish_version(tmp_path, release, MINIMUM)
    after = publish_version(tmp_path, release, "1.19.0-beta.2")
    key = f"manifests/{MINIMUM}.json"
    if failure == "archive":
        site.objects[key] = after
    elif failure == "missing":
        del site.objects[key]
    elif failure == "files":
        del site.objects["installers/" + INSTALLERS[0].filename(MINIMUM)]
    with pytest.raises((RuntimeError, ValueError)):
        release.rollback("../invalid" if failure == "traversal" else MINIMUM)
    assert site.objects["update/beta.json"] == after


def test_only_remove_expired_desktop_files_and_keep_numeric_beta_predecessor(tmp_path, site, release):
    untouched = {
        "invites/someone": b"invite",
        "manifests/keep.json": b"not a release",
        "update/notes.txt": b"operator notes",
        "installers/AI-Team-OS-1.18.1-linux-deb.deb.extra": b"unknown suffix",
        "update/AI-Team-OS-1.18.1-linux-deb.deb": b"misplaced",
        "installers/" + INSTALLERS[1].filename("2.0.0"): b"pending",
    }
    site.objects.update(untouched)
    partial = "installers/" + INSTALLERS[0].filename("1.18.1")
    site.objects[partial] = b"aborted old upload"
    stable = publish_version(tmp_path, release, "1.19.0")
    for number in (9, 10, 11):
        publish_version(tmp_path, release, f"1.20.0-beta.{number}")
    folder, raw = prepare(tmp_path, "1.20.0-beta.12")
    release.rehearse(folder, raw)
    for version in ("1.19.0", "1.20.0-beta.10", "1.20.0-beta.11", "1.20.0-beta.12"):
        assert f"manifests/{version}.json" in site.objects
        assert len([name for name in site.objects if f"AI-Team-OS-{version}-" in name]) == 9
    assert not any("1.20.0-beta.9" in key for key in site.objects)
    assert site.objects["update/stable.json"] == stable
    assert partial not in site.objects
    assert untouched.items() <= site.objects.items()
    assert not any("invites" in path for _, path in site.events)
    release.promote(raw, tested=SYSTEMS)
    assert not any("1.20.0-beta.10" in key for key in site.objects)
    assert site.objects["update/beta.json"] == raw
    assert len(site.objects) == 3 + 3 * 10 + len(untouched)


def test_pruning_failure_preserves_archive_and_can_resume(tmp_path, site, release):
    first = publish_version(tmp_path, release, MINIMUM)
    publish_version(tmp_path, release, "1.19.0-beta.2")
    folder, raw = prepare(tmp_path, "1.19.0-beta.3")
    release.rehearse(folder, raw)
    path = f"/{site.bucket}/installers/{INSTALLERS[-1].filename(MINIMUM)}"
    site.errors["DELETE", path] = 403
    with pytest.raises(RuntimeError):
        release.promote(raw, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == raw
    assert site.objects[f"manifests/{MINIMUM}.json"] == first
    site.errors.clear()
    site.events.clear()
    release.promote(raw, tested=SYSTEMS)
    assert not any(MINIMUM in key for key in site.objects)
    assert not any(method == "PUT" for method, _ in site.events)


def test_public_readback_failure_after_switch_never_triggers_pruning(tmp_path, site, release):
    first = publish_version(tmp_path, release, MINIMUM)
    second = publish_version(tmp_path, release, "1.19.0-beta.2")
    folder, raw = prepare(tmp_path, "1.19.0-beta.3")
    release.rehearse(folder, raw)
    site.readback["/update/beta.json"] = second
    with pytest.raises(publish.PublicationError, match="已写入"):
        release.promote(raw, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == raw
    assert site.objects[f"manifests/{MINIMUM}.json"] == first
    assert not any(method == "DELETE" for method, _ in site.events)


def test_rehearsal_may_not_silently_replace_a_newer_offer(tmp_path, site, release):
    current = publish_version(tmp_path, release, "1.19.0-beta.2")
    older, body = prepare(tmp_path, MINIMUM)
    with pytest.raises(publish.PublicationError):
        release.rehearse(older, body)
    assert site.objects["update/rehearsal.json"] == current


@pytest.mark.parametrize("failure", ["none", "first", "partial", "archive"])
def test_failed_rehearsal_is_never_retained_instead_of_last_public_beta(tmp_path, site, release, failure):
    first = publish_version(tmp_path, release, MINIMUM)
    skipped = "1.19.0-beta.2"
    bad, rejected = prepare(tmp_path, skipped)
    release.rehearse(bad, rejected)
    folder, raw = prepare(tmp_path, "1.19.0-beta.3")
    if failure != "none":
        key = {
            "first": "installers/" + INSTALLERS[3].filename(skipped),
            "partial": "installers/" + INSTALLERS[0].filename(skipped),
            "archive": f"manifests/{skipped}.json",
        }[failure]
        site.errors["DELETE", f"/{site.bucket}/{key}"] = 403
        with pytest.raises(publish.PublicationError):
            release.rehearse(folder, raw)
        site.errors.clear()
        with pytest.raises(publish.PublicationError, match="演练"):
            release.promote(raw, tested=SYSTEMS)
        assert site.objects["update/beta.json"] == first
    release.rehearse(folder, raw)
    release.promote(raw, tested=SYSTEMS)
    assert not any(skipped in key for key in site.objects)
    assert site.objects[f"manifests/{MINIMUM}.json"] == first
    release.rollback(MINIMUM)
    assert site.objects["update/beta.json"] == first


def test_lost_rollback_archive_stops_before_new_publication(tmp_path, site, release):
    original = publish_version(tmp_path, release, MINIMUM)
    folder, raw = prepare(tmp_path, "1.19.0-beta.2")
    release.rehearse(folder, raw)
    del site.objects[f"manifests/{MINIMUM}.json"]
    with pytest.raises(publish.PublicationError, match="归档"):
        release.promote(raw, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == original


def test_rehearsal_replaced_during_slow_readback_stops_promotion(tmp_path, site, release, monkeypatch):
    previous = publish_version(tmp_path, release, MINIMUM)
    folder, raw = prepare(tmp_path, "1.19.0-beta.2")
    release.rehearse(folder, raw)
    fetch = release.site.artifact

    def race(key, entry):
        fetch(key, entry)
        site.objects["update/rehearsal.json"] = previous

    monkeypatch.setattr(release.site, "artifact", race)
    with pytest.raises(publish.PublicationError, match="演练"):
        release.promote(raw, tested=SYSTEMS)
    assert site.objects["update/beta.json"] == previous
