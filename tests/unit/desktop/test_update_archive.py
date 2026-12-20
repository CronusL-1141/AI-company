"""Exercise the release archive without running packaged programs."""

import lzma
import os
import tarfile

import pytest
from unit.desktop.update_payload import make_payload

from desktop.release import archive

MAC_TARGET = "aarch64-apple-darwin"
MAC_X64_TARGET = "x86_64-apple-darwin"
WINDOWS_TARGET = "x86_64-pc-windows-msvc"
LINUX_TARGET = "x86_64-unknown-linux-gnu"
VERSION = "1.19.0-beta.3"
BUILD_ID = "v1.19.0-beta.3-0a1b2c3d-adc2"
VERSION_DIR = f"versions/{BUILD_ID}"
REQUIRES_POSIX_MODE = pytest.mark.skipif(os.name == "nt", reason="requires POSIX permissions")


def identity(target=MAC_TARGET):
    return {"target": target, "version": VERSION, "build_id": BUILD_ID}


@pytest.mark.parametrize("target", [
    pytest.param(MAC_TARGET, marks=REQUIRES_POSIX_MODE),
    pytest.param(MAC_X64_TARGET, marks=REQUIRES_POSIX_MODE),
    pytest.param(LINUX_TARGET, marks=REQUIRES_POSIX_MODE),
    WINDOWS_TARGET,
])
def test_update_archive_preserves_the_payload_and_is_reproducible(tmp_path, target):
    args = identity(target)
    payload = make_payload(tmp_path / "payload", **args)
    long_name = payload / VERSION_DIR / "python" / ("é" * 55 + ".txt")
    long_name.write_bytes(b"long UTF-8 tar path")
    paths = {p.relative_to(payload).as_posix(): p for p in payload.rglob("*") if p.is_file()}
    expected_bytes = sum(path.stat().st_size for path in paths.values())

    package = tmp_path / "release.tar.xz"
    assert archive.create(payload, package, **args) == expected_bytes
    assert archive.validate(package, **args) == expected_bytes
    with tarfile.open(package, "r:xz") as contents:
        assert {m.name.partition("/")[0] for m in contents.getmembers()} == {
            "CURRENT", "versions",
            *(name for name in paths if "/" not in name),
        }
        assert {m.name for m in contents.getmembers() if m.isfile()} == paths.keys()
        for name, path in paths.items():
            assert contents.extractfile(name).read() == path.read_bytes()
        if target != WINDOWS_TARGET:
            assert contents.getmember("aiteam").mode & 0o111 == paths["aiteam"].stat().st_mode & 0o111

    for path in payload.rglob("*"):
        os.utime(path, (1_701_234_567, 1_701_234_567))
    second = tmp_path / "repeat.tar.xz"
    archive.create(payload, second, **args)
    assert second.read_bytes() == package.read_bytes()


def member(name, kind=tarfile.REGTYPE, **fields):
    extra = tarfile.TarInfo(name)
    extra.type = kind
    for field, value in fields.items():
        setattr(extra, field, value)
    return extra


def with_member(package, tmp_path, extra, *, tar_format=tarfile.GNU_FORMAT):
    """Copy the package and append one entry without data."""
    modified = tmp_path / "modified.tar.xz"
    with tarfile.open(package, "r:xz") as source, tarfile.open(
        modified, "w:xz", format=tar_format, encoding="utf-8",
    ) as target:
        for entry in source:
            target.addfile(entry, source.extractfile(entry) if entry.isfile() else None)
        target.addfile(extra)
    return modified


@pytest.fixture
def windows_package(tmp_path):
    args = identity(WINDOWS_TARGET)
    payload = make_payload(tmp_path / "payload", **args)
    package = tmp_path / "good.tar.xz"
    archive.create(payload, package, **args)
    return package


@pytest.mark.parametrize(
    ("path", "kind", "message"),
    [
        ("CURRENT", tarfile.REGTYPE, "Duplicate"),
        ("aiteam.exe", tarfile.DIRTYPE, "Duplicate"),
        ("PREVIOUS", tarfile.REGTYPE, "Unexpected"),
        ("versions/second-build", tarfile.DIRTYPE, "Unexpected"),
        ("/CURRENT", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/../outside", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/C:drive", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/x\\escape", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/COM1.txt", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/nul .txt", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/lpt\N{SUPERSCRIPT THREE}", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/CONOUT$.log", tarfile.DIRTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/trailing.", tarfile.REGTYPE, "Unsafe"),
        (f"{VERSION_DIR}/python/PYTHON.EXE", tarfile.REGTYPE, "Duplicate"),
        (f"{VERSION_DIR}/python/python.exe/data", tarfile.REGTYPE, "directory"),
        (f"{VERSION_DIR}/python/alias", tarfile.SYMTYPE, "Unexpected"),
        (f"{VERSION_DIR}/python/alias", tarfile.LNKTYPE, "Unexpected"),
        (f"{VERSION_DIR}/python/device", tarfile.CHRTYPE, "Unexpected"),
        (f"{VERSION_DIR}/python/pipe", tarfile.FIFOTYPE, "Unexpected"),
    ],
)
def test_validate_refuses_unsafe_members(windows_package, tmp_path, path, kind, message):
    extra = member(path, kind, linkname="CURRENT" if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE} else "")
    with pytest.raises(ValueError, match=message):
        archive.validate(with_member(windows_package, tmp_path, extra), **identity(WINDOWS_TARGET))


@pytest.mark.parametrize("name", ["COM10.txt", "auxiliary.py", "x.nul", "console", "lpt"])
def test_validate_accepts_names_next_to_windows_devices(windows_package, tmp_path, name):
    package = with_member(windows_package, tmp_path, member(f"{VERSION_DIR}/python/{name}", tarfile.DIRTYPE))
    assert archive.validate(package, **identity(WINDOWS_TARGET)) == archive.validate(
        windows_package, **identity(WINDOWS_TARGET))


@pytest.mark.parametrize(("extra", "tar_format", "message"), [
    pytest.param(member(f"{VERSION_DIR}/python/pax", pax_headers={"comment": "metadata"}), tarfile.PAX_FORMAT,
                 "Unexpected", id="pax-header"),
    pytest.param(member(f"{VERSION_DIR}/python/" + "n" * 17_000), tarfile.GNU_FORMAT, "Unexpected",
                 id="long-name-over-16KiB"),
    pytest.param(member(f"{VERSION_DIR}/python/setuid", mode=0o4755), tarfile.GNU_FORMAT, "member header",
                 id="setuid-mode"),
    pytest.param(member(f"{VERSION_DIR}/python/sized", tarfile.DIRTYPE, size=1), tarfile.GNU_FORMAT,
                 "member header", id="directory-with-size"),
])
def test_validate_refuses_headers_the_writer_never_makes(windows_package, tmp_path, extra, tar_format, message):
    package = with_member(windows_package, tmp_path, extra, tar_format=tar_format)
    with pytest.raises(ValueError, match=message):
        archive.validate(package, **identity(WINDOWS_TARGET))


def test_validate_refuses_a_damaged_member_header(windows_package, tmp_path):
    with tarfile.open(windows_package, "r:xz") as contents:
        second = contents.getmembers()[1].offset
    plain = bytearray(lzma.decompress(windows_package.read_bytes()))
    plain[second] ^= 1
    damaged = tmp_path / "damaged.tar.xz"
    damaged.write_bytes(lzma.compress(bytes(plain)))
    with pytest.raises(ValueError, match="Malformed"):
        archive.validate(damaged, **identity(WINDOWS_TARGET))


def test_validate_refuses_wrong_release_identity(windows_package):
    args = identity(WINDOWS_TARGET)
    args["version"] = "1.19.0"
    with pytest.raises(ValueError, match="build.json"):
        archive.validate(windows_package, **args)


@pytest.mark.parametrize(("file", "data", "message"), [
    ("CURRENT", b"other-build\n", "CURRENT"),
    (f"{VERSION_DIR}/dashboard/index.html", b"<html>Modified</html>\n", "dashboard/index.html"),
])
def test_create_publishes_only_verified_payload(tmp_path, file, data, message):
    args = identity(WINDOWS_TARGET)
    payload = make_payload(tmp_path / "payload", **args)
    (payload / file).write_bytes(data)
    package = tmp_path / "release.tar.xz"

    with pytest.raises(ValueError, match=message):
        archive.create(payload, package, **args)
    assert not package.exists()


def test_create_preserves_existing_archive(windows_package, tmp_path):
    original = windows_package.read_bytes()
    args = identity(WINDOWS_TARGET)
    payload = make_payload(tmp_path / "second", **args)
    with pytest.raises(ValueError, match="new update archive path"):
        archive.create(payload, windows_package, **args)
    assert windows_package.read_bytes() == original


@pytest.mark.parametrize("damage", [
    "xz-truncated", "xz-corrupted", "xz-trailing-data", "xz-unchecked",
    "tar-missing-end", "tar-missing-second-block", "tar-bad-end",
])
def test_validate_reads_and_verifies_the_whole_archive(windows_package, tmp_path, damage):
    data = windows_package.read_bytes()
    if damage == "xz-truncated":
        data = data[:-1]
    elif damage == "xz-corrupted":
        index = len(data) - 13
        data = data[:index] + bytes([data[index] ^ 1]) + data[index + 1:]
    elif damage == "xz-trailing-data":
        data += b"unexpected bytes after the checksum"
    elif damage == "xz-unchecked":
        data = lzma.compress(lzma.decompress(data), check=lzma.CHECK_NONE)
    else:
        with tarfile.open(windows_package, "r:xz") as contents:
            last = contents.getmembers()[-1]
        end = last.offset_data + (last.size + 511) // 512 * 512
        plain = lzma.decompress(data)
        tail = {
            "tar-missing-end": b"",
            "tar-missing-second-block": plain[end:end + 512],
            "tar-bad-end": b"x" + plain[end + 1:],
        }[damage]
        data = lzma.compress(plain[:end] + tail)
    broken = tmp_path / "damaged.tar.xz"
    broken.write_bytes(data)
    with pytest.raises(ValueError, match="Invalid update archive"):
        archive.validate(broken, **identity(WINDOWS_TARGET))
