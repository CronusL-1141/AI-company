"""Candidate packaging through the same entry point available to release jobs."""

import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

from desktop.build import write_resources
from desktop.packaging import PackagingError, build

PLATFORMS = [
    pytest.param("Darwin", "arm64", "aarch64-apple-darwin", ("dmg",), id="mac-arm"),
    pytest.param("Darwin", "x86_64", "x86_64-apple-darwin", ("dmg",), id="mac-intel"),
    pytest.param("Windows", "AMD64", "x86_64-pc-windows-msvc", ("nsis",), id="win-x64"),
    pytest.param("Linux", "x86_64", "x86_64-unknown-linux-gnu", ("deb", "rpm"), id="linux-x64"),
]


def executable(target):
    if target.endswith("apple-darwin"):
        cpu = 0x0100000C if target.startswith("aarch64") else 0x01000007
        return b"\xcf\xfa\xed\xfe" + cpu.to_bytes(4, "little") + bytes(24)
    if target.endswith("windows-msvc"):
        dos_header = b"MZ" + bytes(58) + b"\x40\x00\x00\x00"
        return dos_header + b"PE\0\0\x64\x86" + bytes(18)
    return b"\x7fELF\x02\x01\x01" + bytes(11) + b"\x3e\x00" + bytes(44)


@pytest.fixture
def prepare(tmp_path):
    def create(target):
        shell = tmp_path / "shell source"
        shell.mkdir()
        (shell / "Cargo.toml").write_text('[package]\nname = "aiteam-desktop"\n', encoding="utf-8")
        (shell / "Cargo.lock").touch()
        (shell / "tauri.conf.json").write_text('{"productName":"AI Team OS"}', encoding="utf-8")
        (shell / "bundle.conf.json").write_text(
            '{"bundle":{"active":true,"resources":{"payload/":"payload/"}}}', encoding="utf-8"
        )
        tauri_cli = tmp_path / "tauri.js"
        tauri_cli.touch()
        payload = tmp_path / "payload source"
        version = payload / "versions" / "abc.123"
        version.mkdir(parents=True)
        for directory in ("dashboard", "materials"):
            (version / directory).mkdir()
            (version / directory / "entry.txt").write_text(directory, encoding="utf-8")
        write_resources(version)
        (payload / "CURRENT").write_text("abc.123\n", encoding="utf-8")
        (version / "build.json").write_text(
            json.dumps(
                {"schema": 1, "target": target, "build_id": "abc.123", "version": "1.18.2", "python_version": "3.12.16"}
            ),
            encoding="utf-8",
        )
        windows = target.endswith("windows-msvc")
        interpreter = version / ("python/python.exe" if windows else "python/bin/python3.12")
        interpreter.parent.mkdir(parents=True)
        launchers = [payload / (name + (".exe" if windows else "")) for name in ("aiteam", "aiteam-app", "aiteam-host")]
        for path in [interpreter, *launchers]:
            path.write_bytes(executable(target))
            path.chmod(0o755)
        return dict(shell=shell, payload=payload, output=tmp_path / "new candidates", tauri_cli=tauri_cli)

    return create


def use_host(monkeypatch, system, machine):
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    if system == "Linux":
        monkeypatch.setattr(platform, "libc_ver", lambda: ("glibc", "2.35"))


@pytest.fixture
def bundler(monkeypatch):
    calls = []

    def run(command, *, cwd=None, env=None, check=False, **kwargs):
        if command[0] == "/usr/sbin/sysctl":
            return subprocess.CompletedProcess(command, 0, b"0\n")
        if command[0] == "codesign":
            assert Path(command[-1]).exists()
            calls.append((command, None))
            return subprocess.CompletedProcess(command, 0)
        assert command[:1] == ["node"]
        if command[2:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, "tauri-cli 2.13.0\n")
        assert command[2] == "build" and check
        assert env is not None and cwd is not None
        target = command[command.index("--target") + 1]
        formats = command[command.index("--bundles") + 1].split(",")
        root = Path(env["CARGO_TARGET_DIR"]) / target / "release" / "bundle"
        config = json.loads((cwd / command[command.index("--config", command.index("--config") + 1) + 1]).read_text())
        calls.append((command, config, env, cwd))
        if "app" in formats:
            (root / "macos" / "AI Team OS.app").mkdir(parents=True, exist_ok=True)
            formats.remove("app")
        for fmt in formats:
            (root / fmt).mkdir(parents=True, exist_ok=True)
            name, contents = {
                "dmg": ("AI Team OS.dmg", b"koly" + bytes(508)),
                "nsis": ("AI Team OS-setup.exe", executable(target)),
                "deb": ("AI Team OS.deb", b"!<arch>\n"),
                "rpm": ("AI Team OS.rpm", b"\xed\xab\xee\xdb"),
            }[fmt]
            (root / fmt / name).write_bytes(contents)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize(("system", "machine", "target", "formats"), PLATFORMS)
def test_builds_native_candidates_from_a_completed_payload(
    prepare, bundler, monkeypatch, system, machine, target, formats
):
    if os.name == "nt" and system != "Windows":
        pytest.skip("requires POSIX executable modes")
    use_host(monkeypatch, system, machine)
    for var in ("APPLE_SIGNING_IDENTITY", "APPLE_PASSWORD", "TAURI_SIGNING_RPM_KEY"):
        monkeypatch.setenv(var, "unusable-test-value")
    options = prepare(target)
    built = build(target=target, **options)
    extensions = tuple(".exe" if fmt == "nsis" else f".{fmt}" for fmt in formats)
    assert tuple(path.suffix for path in built) == extensions
    assert all(path.parent == options["output"] and path.is_file() for path in built)
    command, config, env, stage = next(call for call in bundler if call[0][0] == "node")
    assert command[command.index("--target") + 1] == target
    native_bundles = ("app", *formats) if system == "Darwin" else formats
    assert command[command.index("--bundles") + 1] == ",".join(native_bundles)
    assert command[-2:] == ["--", "--locked"] and "--ci" in command
    assert env["CI"] == "true"
    assert config["version"] == "1.18.2"
    assert not {"APPLE_SIGNING_IDENTITY", "APPLE_PASSWORD", "TAURI_SIGNING_RPM_KEY"}.intersection(env)
    assert stage != options["shell"] and not stage.exists()
    assert not (options["shell"] / "payload").exists()
    if system == "Darwin":
        assert config["bundle"]["macOS"]["signingIdentity"] == "-"
        assert config["bundle"]["macOS"]["minimumSystemVersion"] == "11.0"
        assert "--no-sign" not in command
        assert any(call[0][:2] == ["codesign", "--verify"] for call in bundler)
    elif system == "Windows":
        windows = config["bundle"]["windows"]
        assert env["AITEAM_PACKAGING_PYTHON"] == sys.executable
        assert windows["nsis"]["installerHooks"] == "windows/installer-hooks.nsh"
        assert windows["nsis"]["installMode"] == "currentUser"
        assert windows["webviewInstallMode"] == {"type": "offlineInstaller", "silent": True}
        assert "--no-sign" in command
    else:
        linux = config["bundle"]["linux"]
        assert linux["deb"]["depends"] == ["libc6", "libgcc-s1", "x11-utils", "wayland-utils"]
        assert linux["rpm"]["depends"] == ["glibc", "libgcc", "xdpyinfo", "wayland-utils"]


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("Darwin", "arm64", "x86_64-apple-darwin"),
        ("Darwin", "x86_64", "x86_64-unknown-linux-gnu"),
        ("Windows", "ARM64", "x86_64-pc-windows-msvc"),
    ],
)
def test_rejects_wrong_build_host_before_tauri(prepare, bundler, monkeypatch, system, machine, target):
    use_host(monkeypatch, system, machine)
    options = prepare(target)
    with pytest.raises(PackagingError, match="native host"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


def test_a_modified_adapter_cannot_be_packed_after_payload_validation(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    (options["payload"] / "versions/abc.123/materials/entry.txt").write_text("modified")
    with pytest.raises(PackagingError, match="entry.txt"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX executable modes")
def test_rejects_mislabeled_native_interpreter_before_tauri(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Darwin", "arm64")
    target = "aarch64-apple-darwin"
    options = prepare(target)
    interpreter = options["payload"] / "versions/abc.123/python/bin/python3.12"
    interpreter.write_bytes(executable("x86_64-apple-darwin"))
    with pytest.raises(PackagingError, match="architecture.*python3.12"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.mark.skipif(os.name == "nt", reason="tests POSIX symlink and mode semantics")
def test_links_and_executable_bits_survive_resource_staging(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    bindir = options["payload"] / "versions/abc.123/python/bin"
    (bindir / "python3").symlink_to("python3.12")
    (bindir / "linked-dir").symlink_to("../../materials", target_is_directory=True)
    tool = subprocess.run

    def check_resources(command, **kwargs):
        if command[2] == "build":
            staged = kwargs["cwd"] / "payload/versions/abc.123/python/bin"
            assert (staged / "python3").read_bytes() == executable(target)
            assert not (staged / "python3").is_symlink()
            assert (staged / "python3").stat().st_mode & 0o111 == 0o111
            assert (staged / "linked-dir/entry.txt").read_text(encoding="utf-8") == "materials"
        return tool(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_resources)
    build(target=target, **options)
    assert (bindir / "python3").is_symlink()


@pytest.mark.parametrize(
    ("field", "value"),
    [("schema", True), ("build_id", "another-build"), ("target", "x86_64-apple-darwin")],
)
def test_rejects_mismatched_build_metadata(prepare, bundler, monkeypatch, field, value):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    manifest_path = options["payload"] / "versions/abc.123/build.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PackagingError, match="manifest must match"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.mark.parametrize("current", ["../abc.123\n", "abc.123\n\r\n", "CON.ext\n", "VERSIONS\n", "abc.123.\n"])
def test_rejects_invalid_current_pointer(prepare, bundler, monkeypatch, current):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    (options["payload"] / "CURRENT").write_bytes(current.encode())
    with pytest.raises(PackagingError, match="invalid CURRENT"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX links")
def test_rejects_payload_links_pointing_outside_the_seed(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    (options["payload"].parent / "outside.txt").write_text("outside", encoding="utf-8")
    (options["payload"] / "outside").symlink_to("../outside.txt")
    with pytest.raises(PackagingError, match="payload link points outside"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


def test_rejects_intel_on_translated_macos(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Darwin", "x86_64")
    target = "x86_64-apple-darwin"
    options = prepare(target)
    tool = subprocess.run

    def translated(command, **kwargs):
        if command[0] == "/usr/sbin/sysctl":
            return subprocess.CompletedProcess(command, 0, b"1\n")
        return tool(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", translated)
    with pytest.raises(PackagingError, match="native host.*Rosetta"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX executable modes")
def test_old_rpm_cannot_mask_a_partial_linux_rebuild(prepare, bundler, monkeypatch, tmp_path):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    cache = tmp_path / "Cargo cache"
    rpm = cache / target / "release/bundle/rpm/AI Team OS.rpm"
    rpm.parent.mkdir(parents=True)
    rpm.write_bytes(b"old rpm from a previous run")
    before = rpm.stat()
    tool = subprocess.run

    def partial(command, **kwargs):
        if command[2] == "build":
            command = [*command]
            command[command.index("--bundles") + 1] = "deb"
        return tool(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", partial)
    with pytest.raises(PackagingError, match="one newly generated rpm installer"):
        build(target=target, cargo_target_dir=cache, **options)
    assert not options["output"].exists()
    assert rpm.stat().st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(subprocess, "run", tool)
    assert len(build(target=target, cargo_target_dir=cache, **options)) == 2


def test_rejects_output_inside_shell_source(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    options["output"] = options["shell"] / "output"
    with pytest.raises(PackagingError, match="outside the sources and payload"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


def test_rejects_mismatched_architecture_in_an_additional_packaged_runtime(prepare, bundler, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    manifests = options["payload"] / "versions"
    (manifests / "foreign").mkdir()
    (manifests / "foreign" / "build.json").write_text(
        json.dumps({"schema": 1, "target": "aarch64-apple-darwin", "build_id": "foreign"}), encoding="utf-8"
    )
    with pytest.raises(PackagingError, match="manifest must match build foreign"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()


@pytest.fixture
def universal_extension():
    def create(options):
        path = options["payload"] / "versions/abc.123/python/lib/fixture.cpython-312-darwin.so"
        path.parent.mkdir()
        images = [executable("x86_64-apple-darwin"), executable("aarch64-apple-darwin")]
        # FAT_MAGIC, two 20-byte fat_arch entries, then their two Mach-O images.
        data = bytearray(b"\xca\xfe\xba\xbe\0\0\0\2")
        offset = 48
        for image, subtype in zip(images, (3, 0), strict=True):
            cpu = int.from_bytes(image[4:8], "little")
            for value in (cpu, subtype, offset, len(image), 0):
                data.extend(value.to_bytes(4, "big"))
            offset += len(image)
        data.extend(b"".join(images))
        path.write_bytes(data)
        path.chmod(0o644)
        return path, bytes(data)

    return create


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX executable modes")
@pytest.mark.parametrize(("machine", "target"), [("arm64", "aarch64-apple-darwin"), ("x86_64", "x86_64-apple-darwin")])
def test_signs_only_the_requested_universal_macho_slice(
    prepare, bundler, universal_extension, monkeypatch, machine, target
):
    use_host(monkeypatch, "Darwin", machine)
    options = prepare(target)
    source, original = universal_extension(options)
    tool = subprocess.run
    operations = []

    def run(command, **kwargs):
        if command[0] == "/usr/bin/lipo":
            assert command[1:3] == ["-thin", machine]
            staged = Path(command[3])
            assert staged != source and staged.read_bytes() == original
            assert command[4] == "-output" and kwargs["check"]
            output = Path(command[5])
            assert output != staged
            output.write_bytes(executable(target))
            output.chmod(0o755)
            operations.append("thin")
            return subprocess.CompletedProcess(command, 0)
        if command[:2] == ["codesign", "--force"] and Path(command[-1]).name == source.name:
            staged = Path(command[-1])
            assert staged.read_bytes() == executable(target)
            assert staged.stat().st_mode & 0o777 == 0o644
            operations.append("sign")
        return tool(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert len(build(target=target, **options)) == 1
    assert operations == ["thin", "sign"]
    assert source.read_bytes() == original and source.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX executable modes")
@pytest.mark.parametrize("failure", ["missing-slice", "wrong-output", "non-macho-output"])
def test_rejects_an_unusable_universal_macho_slice(prepare, bundler, universal_extension, monkeypatch, failure):
    use_host(monkeypatch, "Darwin", "arm64")
    target = "aarch64-apple-darwin"
    options = prepare(target)
    source, original = universal_extension(options)
    tool = subprocess.run

    def run(command, **kwargs):
        if command[0] != "/usr/bin/lipo":
            return tool(command, **kwargs)
        if failure == "missing-slice":
            raise subprocess.CalledProcessError(1, command, stderr="fat file does not contain arm64")
        output = executable("x86_64-apple-darwin") if failure == "wrong-output" else b"not a Mach-O image"
        Path(command[5]).write_bytes(output)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    expected = "does not contain arm64" if failure == "missing-slice" else "wrong architecture after extracting"
    with pytest.raises(PackagingError, match=expected):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()
    assert source.read_bytes() == original


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX executable modes")
def test_rejects_universal_macho_in_linux_payload(prepare, bundler, universal_extension, monkeypatch):
    use_host(monkeypatch, "Linux", "x86_64")
    target = "x86_64-unknown-linux-gnu"
    options = prepare(target)
    universal_extension(options)
    with pytest.raises(PackagingError, match="wrong architecture.*universal Mach-O"):
        build(target=target, **options)
    assert not bundler and not options["output"].exists()
