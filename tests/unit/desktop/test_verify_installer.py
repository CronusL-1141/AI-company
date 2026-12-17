"""Audit final package contents through the release CLI with synthetic native readers."""

import json
import os
import plistlib
import shutil
import struct
import subprocess
import tarfile
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest
from testlib import hatchling

from aiteam.desktop import resources
from desktop.bundle.assembly import WINDOWS_MODULE_PATH
from desktop.bundle.assets import cpython_asset
from desktop.installer_check import media
from desktop.installer_check.__main__ import main

TARGET = "x86_64-unknown-linux-gnu"
MAC_TARGET = "aarch64-apple-darwin"
WIN_TARGET = "x86_64-pc-windows-msvc"
BUILD = "candidate-123"
VERSION = "1.2.3"
MATERIALS = (
    "LICENSE",
    "install.py",
    "plugin/hooks/hooks.json",
    "plugin/harness/codex/hooks.json",
    "plugin/harness/codex/hook-trust.lock",
)
ROOT = Path(__file__).resolve().parents[3]
DASHBOARD = {
    "index.html": b'<script src="/assets/app.js"></script><link rel="stylesheet" href="/assets/app.css">',
    "assets/app.js": b"window.test = true;",
    "assets/app.css": b"body { color: red; }",
    "assets/route.js": b"export default {};",
    "assets/test.woff2": b"font bytes",
    "assets/icon.svg": b"<svg/>",
}


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("AITEAM_", "CLAUDE", "CODEX", "ANTHROPIC_", "OPENAI_", "AXIOM", "XDG_")):
            monkeypatch.delenv(key, raising=False)
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
                "AITEAM_DB_PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))


def _write(root, name, data, *, executable=False):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if executable:
        path.chmod(0o755)
    return path


def _elf(machine=62):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<H", header, 18, machine)
    return bytes(header)


def _mach_o():
    return struct.pack("<II", 0xFEEDFACF, 0x0100000C) + bytes(56)


def _pe(machine=0x8664):
    header = bytearray(70)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    header[64:68] = b"PE\0\0"
    struct.pack_into("<H", header, 68, machine)
    return bytes(header)


def _handwritten_metadata(version):
    return {f"ai_team_os-{version}.dist-info/METADATA": f"Name: ai-team-os\nVersion: {version}\n\n".encode()}


def _built_metadata(tmp_path, version):
    """The metadata the real build backend writes for this project, as pip would install it."""
    source = tmp_path / "project"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    settings = tomllib.loads(pyproject)
    declaration = 'version = "{}"'.format
    assert pyproject.count(declaration(settings["project"]["version"])) == 1
    _write(source, "pyproject.toml", pyproject.replace(
        declaration(settings["project"]["version"]), declaration(version)).encode())
    shipped = settings["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for name in ("README.md", "src/aiteam/__init__.py", *shipped):
        _write(source, name, b"")
    wheel = next(hatchling("builders.wheel").WheelBuilder(str(source)).build(directory=str(tmp_path / "wheels")))
    with ZipFile(wheel) as archive:
        return {name: archive.read(name) for name in archive.namelist() if ".dist-info/" in name}


def _tree(tmp_path, target=TARGET, *, version=VERSION, wheel=None):
    root, approved = tmp_path / "packaged-tree", tmp_path / "approved"
    if target == MAC_TARGET:
        bundle = root / "AI Team OS.app"
        application, resource_dir = bundle / "Contents/MacOS/aiteam-desktop", bundle / "Contents/Resources"
        _write(bundle, "Contents/Info.plist", plistlib.dumps({
            "CFBundleIdentifier": "io.aiteamos.desktop", "CFBundleShortVersionString": version,
            "CFBundleExecutable": "aiteam-desktop", "CFBundlePackageType": "APPL",
            "LSMinimumSystemVersion": "11.0",
        }))
        binary = _mach_o()
    elif target == WIN_TARGET:
        application, resource_dir = root / "aiteam-desktop.exe", root
        binary = _pe()
    else:
        application, resource_dir = root / "usr/bin/aiteam-desktop", root / "usr/lib/AI Team OS"
        _write(root, "usr/share/applications/AI Team OS.desktop", b"[Desktop Entry]\nExec=aiteam-desktop\n")
        binary = _elf()
    payload = resource_dir / "payload"
    build = payload / "versions" / BUILD
    python_version, _ = cpython_asset(target)
    _write(root, application.relative_to(root), binary, executable=True)
    _write(resource_dir, "licenses/Lucide.txt", (ROOT / "desktop/shell/icons/LICENSE-Lucide.txt").read_bytes())
    _write(payload, "CURRENT", f"{BUILD}\n".encode())
    for name in ("aiteam", "aiteam-app", "aiteam-host"):
        _write(payload, name + ".exe" if target == WIN_TARGET else name, binary, executable=True)
    _write(build, "build.json", json.dumps({
        "schema": 1, "target": target, "build_id": BUILD, "version": version, "python_version": python_version,
        "hook_releases": {"cc": "test-cc", "codex": "test-codex"},
    }).encode())
    for name, data in DASHBOARD.items():
        _write(approved, name, data)
        _write(build / "dashboard", name, data)
    for name in MATERIALS:
        _write(build / "materials", name, (ROOT / name).read_bytes())
    runtime = build / "python"
    if target == WIN_TARGET:
        _write(runtime, "python.exe", binary, executable=True)
        _write(runtime, "python312.dll", binary)
        _write(runtime, "python312._pth", WINDOWS_MODULE_PATH.encode())
        header, stdlib = "include/patchlevel.h", runtime / "Lib"
        extensions = runtime / "DLLs"
        suffix = ".pyd"
    else:
        _write(runtime, "bin/python3.12", binary, executable=True)
        library = "libpython3.12.dylib" if target == MAC_TARGET else "libpython3.12.so.1.0"
        _write(runtime, "lib/" + library, binary)
        header, stdlib = "include/python3.12/patchlevel.h", runtime / "lib/python3.12"
        extensions = stdlib / "lib-dynload"
        suffix = ".cpython-312-platform.so"
    _write(runtime, header, f'#define PY_VERSION "{python_version}"\n'.encode())
    _write(stdlib, "ssl.py", b"# ssl\n")
    _write(stdlib, "sqlite3/__init__.py", b"# sqlite\n")
    for name in ("_ssl", "_sqlite3"):
        _write(extensions, name + suffix, binary)
    site = stdlib / "site-packages"
    for name in ("aiteam/__main__.py", "aiteam/desktop/host.py", "aiteam/mcp/entry.py"):
        _write(site, name, b"# module\n")
        _write(build / "materials/src", name, b"# module\n")
    for name, data in (wheel or _handwritten_metadata(version)).items():
        _write(site, name, data)
    _write(build, "resources.json", json.dumps(resources.inventory(build)).encode())
    return root, approved, build


_MAC_BUILD = """Load command 10
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform MACOS
    minos 11.0
      sdk 15.5
   ntools 1
     tool LD
  version 1167.5
"""
_MAC_LEGACY = """Load command 7
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version 10.13
      sdk 26.5
"""


def _readers(
    monkeypatch, tree, *, version=VERSION, architecture="amd64", windows_archive=None, archive_type="Nsis",
    rpm_webkit="libwebkit2gtk-4.1.so.0()(64bit)", readonly=True, valid_image=True, mac_builds=None,
):
    activity = []

    def run(command, **kwargs):
        tool = Path(command[0]).name
        activity.append(tuple(command))
        assert kwargs["check"] and kwargs["env"]["HOME"] not in {str(Path.home()), str(ROOT)}
        if tool == "git":
            assert command[:4] == ["git", "ls-files", "-z", "--"]
            assert kwargs["cwd"] == ROOT
            data = b"\0".join(name.encode() for name in MATERIALS) + b"\0"
        elif tool == "dpkg-deb" and "--fsys-tarfile" in command:
            with tarfile.open(fileobj=kwargs["stdout"], mode="w:") as archive:
                archive.add(tree, arcname=".")
            data = b""
        elif tool == "dpkg-deb" and "--show" in command:
            data = f"ai-team-os\n{version}\n{architecture}\n".encode()
            data += b"libwebkit2gtk-4.1-0, libgtk-3-0, libc6, libgcc-s1, x11-utils, wayland-utils\n"
        elif tool == "rpm" and "--queryformat" in command:
            data = f"ai-team-os\n{version}\n{architecture}\n".encode()
        elif tool == "rpm" and "--requires" in command:
            data = f"glibc >= 2.34\nlibgcc\n{rpm_webkit}\nlibgtk-3.so.0()(64bit)\nxdpyinfo\nwayland-utils\n".encode()
        elif tool == "bsdtar":
            shutil.copytree(tree, command[command.index("-C") + 1], dirs_exist_ok=True)
            data = b""
        elif tool == "hdiutil" and command[1] == "verify":
            if not valid_image:
                raise subprocess.CalledProcessError(1, command, stderr=b"invalid DMG checksum")
            data = b""
        elif tool == "hdiutil" and command[1] == "attach":
            assert {"-readonly", "-nobrowse", "-noautoopen"} <= set(command)
            shutil.copytree(tree, command[command.index("-mountpoint") + 1], dirs_exist_ok=True)
            data = b""
        elif tool == "hdiutil" and command[1] == "detach":
            data = b""
        elif tool == "vtool":
            assert command[1] == "-show-build" and Path(command[2]).is_file()
            build = (mac_builds or {}).get(Path(command[2]).name, _MAC_BUILD)
            data = f"{command[2]}:\n{build}".encode()
        elif tool == "codesign":
            assert command[1:4] == ("--verify", "--strict", "--deep")
            data = b""
        elif tool == "powershell.exe":
            assert Path(kwargs["env"]["DESKTOP_AUDIT_INSTALLER"]).is_file()
            data = f"{version}\n".encode()
        elif tool == "7z":
            data = _windows_reader(command, windows_archive, archive_type)
        else:
            pytest.fail(f"Unexpected external command: {command}")
        return subprocess.CompletedProcess(command, 0, stdout=data, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(media, "_read_only_mount", lambda mount: readonly)
    return activity


WEBVIEW = "$TEMP/MicrosoftEdgeWebView2RuntimeInstaller.exe"


def _windows_reader(command, archive, archive_type):
    assert "-tNsis" in command
    if command[1] == "l":
        files = [path.relative_to(archive).as_posix() for path in archive.rglob("*") if path.is_file()]
        entries = "".join(f"Path = {path}\nSize = \n\n" for path in files)
        return f"-------\nType = {archive_type}\n\n----------\n{entries}".encode()
    assert command[1] == "x"
    output = Path(next(arg[2:] for arg in command if arg.startswith("-o")))
    entries = command[command.index("--") + 2:]
    if not entries:
        shutil.copytree(archive, output, dirs_exist_ok=True)
    for path in entries:
        destination = output / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive / path, destination)
    return b""


def _arguments(tmp_path, approved, kind="deb", target=TARGET, *, version=VERSION):
    suffix, magic = {
        "deb": (".deb", b"!<arch>\n"),
        "rpm": (".rpm", b"\xed\xab\xee\xdb"),
        "dmg": (".dmg", b"koly" + bytes(508)),
        "nsis": ("-setup.exe", _pe(0x14C)),
    }[kind]
    installer = _write(tmp_path, "candidate" + suffix, magic)
    return [
        "--installer", str(installer), "--target", target, "--build-id", BUILD, "--version", version,
        "--dashboard", str(approved), "--output", str(tmp_path / "unpacked"),
    ]


def test_deb_extracts_and_returns_paths_for_followup(tmp_path, monkeypatch, capsys):
    tree, approved, _ = _tree(tmp_path)
    _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved)) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "deb"
    assert result["target"] == TARGET
    assert result["build_id"] == BUILD
    assert result["version"] == VERSION
    assert Path(result["application"]) == tmp_path / "unpacked/usr/bin/aiteam-desktop"
    assert (Path(result["payload"]) / "CURRENT").read_text().strip() == BUILD
    assert result["unpacked_bytes"] == sum(path.stat().st_size for path in tree.rglob("*") if path.is_file())


def test_deb_refuses_dashboard_rewritten_along_with_package_inventory(tmp_path, monkeypatch, capsys):
    tree, approved, build = _tree(tmp_path)
    (build / "dashboard/assets/route.js").write_bytes(b"stale route")
    (build / "resources.json").write_text(json.dumps(resources.inventory(build)))
    _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved)) == 1

    assert "assets/route.js" in capsys.readouterr().err
    assert not (tmp_path / "unpacked").exists()


def test_rpm_retains_linux_application_and_payload(tmp_path, monkeypatch, capsys):
    tree, approved, _ = _tree(tmp_path)
    _readers(monkeypatch, tree, architecture="x86_64")

    assert main(_arguments(tmp_path, approved, "rpm")) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "rpm"
    assert Path(result["application"]).is_file()


@pytest.mark.parametrize(("kind", "architecture"), [("deb", "amd64"), ("rpm", "x86_64")])
@pytest.mark.parametrize(("package_version", "status"), [("1.2.3~beta.2", 0), ("1.2.3-beta.2", 1)])
def test_linux_audits_beta_version_in_package_metadata(
    tmp_path, monkeypatch, capsys, kind, architecture, package_version, status,
):
    version = "1.2.3-beta.2"
    tree, approved, _ = _tree(tmp_path, version=version)
    _readers(monkeypatch, tree, version=package_version, architecture=architecture)

    assert main(_arguments(tmp_path, approved, kind, version=version)) == status

    result = capsys.readouterr()
    if status:
        assert "metadata must report version 1.2.3~beta.2" in result.err
        assert not (tmp_path / "unpacked").exists()
    else:
        assert json.loads(result.out)["version"] == version


@pytest.mark.parametrize("capability", ["", "libwebkit2gtk-4.1.so.0", "libwebkit2gtk-4.0.so.37()(64bit)"])
def test_rpm_rejects_missing_or_wrong_webkit_abi(tmp_path, monkeypatch, capsys, capability):
    tree, approved, _ = _tree(tmp_path)
    _readers(monkeypatch, tree, architecture="x86_64", rpm_webkit=capability)
    assert main(_arguments(tmp_path, approved, "rpm")) == 1
    assert "libwebkit2gtk-4.1.so.0()(64bit)" in capsys.readouterr().err


def test_dmg_checks_the_mounted_bundle_and_detaches(tmp_path, monkeypatch, capsys):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET)
    calls = _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "dmg"
    assert Path(result["application"]) == tmp_path / "unpacked/AI Team OS.app/Contents/MacOS/aiteam-desktop"
    assert [(Path(cmd[0]).name, cmd[1]) for cmd in calls if Path(cmd[0]).name in {"hdiutil", "codesign"}] == [
        ("hdiutil", "verify"), ("hdiutil", "attach"), ("codesign", "--verify"), ("hdiutil", "detach"),
    ]


# Build backends in the supported range disagree on the notation: 1.32.0 writes 1.2.3b2, 1.33.0 keeps the project's.
@pytest.mark.parametrize(("wheel_version", "status"), [
    ("1.2.3b2", 0), ("1.2.3-beta.2", 0), ("1.2.3b1", 1), ("1.2.3-beta.1", 1), ("1.2.3", 1), ("not a version", 1),
])
def test_beta_installer_matches_either_notation_of_the_wheel_version(
    tmp_path, monkeypatch, capsys, wheel_version, status,
):
    version = "1.2.3-beta.2"
    tree, approved, _ = _tree(tmp_path, MAC_TARGET, version=version, wheel=_handwritten_metadata(wheel_version))
    _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET, version=version)) == status

    result = capsys.readouterr()
    if status:
        assert f"wheel must report version {version}, got {wheel_version}" in result.err
        assert not (tmp_path / "unpacked").exists()
    else:
        assert json.loads(result.out)["version"] == version


@pytest.mark.parametrize("version", ["1.2.3", "1.2.3-beta.2"])
def test_installer_accepts_the_wheel_its_own_build_backend_writes(tmp_path, monkeypatch, capsys, version):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET, version=version, wheel=_built_metadata(tmp_path, version))
    _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET, version=version)) == 0

    assert json.loads(capsys.readouterr().out)["version"] == version


@pytest.mark.parametrize("declared", [None, "11.x", "10.13", 11], ids=["missing", "invalid", "too-low", "number"])
def test_dmg_requires_a_truthful_macos_minimum(tmp_path, monkeypatch, capsys, declared):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET)
    info = tree / "AI Team OS.app/Contents/Info.plist"
    fields = plistlib.loads(info.read_bytes())
    if declared is None:
        del fields["LSMinimumSystemVersion"]
    else:
        fields["LSMinimumSystemVersion"] = declared
    info.write_bytes(plistlib.dumps(fields))
    calls = _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == 1
    assert "LSMinimumSystemVersion" in capsys.readouterr().err
    assert calls[-1][1] == "detach"
    assert not (tmp_path / "unpacked").exists()


@pytest.mark.parametrize(("build", "passes"), [
    pytest.param(_MAC_LEGACY, True, id="older-intel-command"),
    pytest.param(_MAC_BUILD.replace("11.0", "11.0.0"), True, id="same-version"),
    pytest.param(_MAC_BUILD.replace("11.0", "11.0.1"), False, id="patch-level"),
    pytest.param(_MAC_LEGACY.replace("10.13", "12.1"), False, id="legacy-higher"),
    pytest.param(_MAC_LEGACY + "helper (architecture arm64):\n" + _MAC_BUILD.replace("11.0", "13.0"),
                 False, id="second-slice"),
    pytest.param("", False, id="no-deployment-target"),
])
def test_dmg_checks_every_macho_even_outside_python(tmp_path, monkeypatch, capsys, build, passes):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET)
    _write(tree, "AI Team OS.app/Contents/Helpers/worker", _mach_o())
    _readers(monkeypatch, tree, mac_builds={"worker": build})

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == (0 if passes else 1)
    if not passes:
        assert "worker" in capsys.readouterr().err
        assert not (tmp_path / "unpacked").exists()


@pytest.mark.parametrize("valid_image", [False, True], ids=["invalid-image", "writable-mount"])
def test_dmg_stops_before_reading_app_on_invalid_image_or_writable_mount(tmp_path, monkeypatch, capsys, valid_image):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET)
    calls = _readers(monkeypatch, tree, readonly=False, valid_image=valid_image)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == 1

    assert ("read-only" if valid_image else "invalid DMG checksum") in capsys.readouterr().err
    assert [cmd[1] for cmd in calls] == (["verify", "attach", "detach"] if valid_image else ["verify"])
    assert not (tmp_path / "unpacked").exists()


@pytest.mark.parametrize("builtin", [True, False, None])
def test_mac_ssl_can_be_builtin_only_with_a_matching_cpython_registration(tmp_path, monkeypatch, capsys, builtin):
    tree, approved, build = _tree(tmp_path, MAC_TARGET)
    stdlib = build / "python/lib/python3.12"
    (stdlib / "lib-dynload/_ssl.cpython-312-platform.so").unlink()
    initializer = "PyInit__ssl" if builtin else "PyInit_other"
    table = 'struct _inittab _PyImport_Inittab[] = {\n    {"_ssl", ' + initializer + '},\n};\n'
    if builtin is not None:
        _write(stdlib / "config-3.12-darwin", "config.c", table.encode())
    _readers(monkeypatch, tree)
    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == (0 if builtin else 1)
    if not builtin:
        assert "_ssl" in capsys.readouterr().err


def test_dmg_detaches_when_native_metadata_differs(tmp_path, monkeypatch, capsys):
    tree, approved, _ = _tree(tmp_path, MAC_TARGET)
    info = tree / "AI Team OS.app/Contents/Info.plist"
    fields = plistlib.loads(info.read_bytes())
    fields["CFBundleShortVersionString"] = "1.2.2"
    info.write_bytes(plistlib.dumps(fields))
    calls = _readers(monkeypatch, tree)

    assert main(_arguments(tmp_path, approved, "dmg", MAC_TARGET)) == 1

    assert "CFBundleShortVersionString" in capsys.readouterr().err
    assert calls[-1][1] == "detach"
    assert not (tmp_path / "unpacked").exists()


def _windows_archive(tmp_path, tree, *, webview_size=32 * 1024 * 1024):
    archive = tmp_path / "nsis-archive"
    shutil.copytree(tree, archive / "$INSTDIR")
    if webview_size:
        with _write(archive, WEBVIEW, _pe(0x14C)).open("r+b") as stream:
            stream.truncate(webview_size)
    return archive


@pytest.mark.parametrize("isolated", [False, True], ids=["offline-unpack", "isolated-install"])
def test_nsis_checks_the_offline_webview_and_64_bit_application(tmp_path, monkeypatch, capsys, isolated):
    tree, approved, _ = _tree(tmp_path, WIN_TARGET)
    archive = _windows_archive(tmp_path, tree)
    _readers(monkeypatch, tree, windows_archive=archive)
    args = _arguments(tmp_path, approved, "nsis", WIN_TARGET)
    if isolated:
        args += ["--installed-root", str(tree)]

    assert main(args) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "nsis"
    assert result["inspection"] == ("isolated-install" if isolated else "extracted")
    assert Path(result["application"]).read_bytes() == _pe()


def test_nsis_retains_product_version_with_beta_suffix(tmp_path, monkeypatch, capsys):
    version = "1.2.3-beta.2"
    tree, approved, _ = _tree(tmp_path, WIN_TARGET, version=version)
    _readers(monkeypatch, tree, version=version, windows_archive=_windows_archive(tmp_path, tree))

    assert main(_arguments(tmp_path, approved, "nsis", WIN_TARGET, version=version)) == 0

    assert json.loads(capsys.readouterr().out)["version"] == version


@pytest.mark.parametrize("defect", ["duplicate", "wrong-place"])
def test_nsis_requires_one_offline_installer_at_the_tauri_destination(tmp_path, monkeypatch, capsys, defect):
    tree, approved, _ = _tree(tmp_path, WIN_TARGET)
    archive = _windows_archive(tmp_path, tree)
    installer = archive / WEBVIEW
    if defect == "duplicate":
        shutil.copyfile(installer, archive / installer.name)
    else:
        installer.rename(archive / "$INSTDIR" / installer.name)
    _readers(monkeypatch, tree, windows_archive=archive)

    assert main(_arguments(tmp_path, approved, "nsis", WIN_TARGET)) == 1
    assert "offline WebView2 installer" in capsys.readouterr().err
    assert not (tmp_path / "unpacked").exists()


@pytest.mark.parametrize("size", [0, 32 * 1024 * 1024 - 1], ids=["missing", "too-small"])
def test_nsis_refuses_missing_or_undersized_webview(tmp_path, monkeypatch, capsys, size):
    tree, approved, _ = _tree(tmp_path, WIN_TARGET)
    archive = _windows_archive(tmp_path, tree, webview_size=size)
    _readers(monkeypatch, tree, windows_archive=archive)

    assert main(_arguments(tmp_path, approved, "nsis", WIN_TARGET)) == 1

    assert "offline WebView2 installer" in capsys.readouterr().err
    assert not (tmp_path / "unpacked").exists()


def test_nsis_refuses_a_different_isolated_install(tmp_path, monkeypatch, capsys):
    tree, approved, _ = _tree(tmp_path, WIN_TARGET)
    archive = _windows_archive(tmp_path, tree)
    (tree / "aiteam-desktop.exe").write_bytes(_pe() + b"changed")
    _readers(monkeypatch, tree, windows_archive=archive)
    args = _arguments(tmp_path, approved, "nsis", WIN_TARGET) + ["--installed-root", str(tree)]

    assert main(args) == 1

    assert "differs from NSIS archive" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("version", "archive_type", "message"),
    [("1.2.2", "Nsis", "NSIS setup version"), (VERSION, "PE", "does not contain an NSIS archive")],
    ids=["wrong-pe-version", "wrong-archive-type"],
)
def test_nsis_refuses_wrong_setup_metadata(tmp_path, monkeypatch, capsys, version, archive_type, message):
    tree, approved, _ = _tree(tmp_path, WIN_TARGET)
    archive = _windows_archive(tmp_path, tree)
    _readers(monkeypatch, tree, windows_archive=archive, version=version, archive_type=archive_type)

    assert main(_arguments(tmp_path, approved, "nsis", WIN_TARGET)) == 1

    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("wrong-cpu", "Wrong architecture"),
        ("wrong-version", "version 1.2.3 and architecture amd64"),
        ("wrong-package-arch", "version 1.2.3 and architecture amd64"),
        ("missing-entry", "aiteam-host"),
        ("two-builds", "only the selected build"),
        ("wrong-python-version", "CPython header"),
        ("missing-material", "plugin/harness/codex/hook-trust.lock"),
        ("changed-wheel-module", "src/aiteam/desktop/host.py"),
        ("missing-dashboard-icon", "assets/icon.svg"),
        ("different-build-id", "CURRENT selects"),
        ("weak-native-content", "Unexpected installer format"),
    ],
)
def test_installer_refuses_inconsistent_media(tmp_path, monkeypatch, capsys, change, message):
    tree, approved, build = _tree(tmp_path)
    args = _arguments(tmp_path, approved)
    if change == "wrong-cpu":
        (build / "python/lib/libpython3.12.so.1.0").write_bytes(_elf(machine=183))
    elif change == "missing-entry":
        (build.parents[1] / "aiteam-host").unlink()
    elif change == "two-builds":
        (build.parent / "stale-build").mkdir()
    elif change == "wrong-python-version":
        (build / "python/include/python3.12/patchlevel.h").write_text('#define PY_VERSION "3.12.0"\n')
    elif change == "missing-material":
        (build / "materials/plugin/harness/codex/hook-trust.lock").unlink()
    elif change == "changed-wheel-module":
        (build / "materials/src/aiteam/desktop/host.py").write_text("pass\n")
    elif change == "missing-dashboard-icon":
        (build / "dashboard/assets/icon.svg").unlink()
    elif change == "different-build-id":
        args[args.index("--build-id") + 1] = "candidate-999"
    elif change == "weak-native-content":
        Path(args[1]).write_bytes(b"not a package")
    (build / "resources.json").write_text(json.dumps(resources.inventory(build)))
    _readers(
        monkeypatch, tree, version="1.2.2" if change == "wrong-version" else VERSION,
        architecture="arm64" if change == "wrong-package-arch" else "amd64",
    )

    assert main(args) == 1

    assert message in capsys.readouterr().err
    assert not (tmp_path / "unpacked").exists()
