"""Exercise the desktop packaging CLI with isolated native-tool substitutes."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.desktop.resources import inventory
from desktop import packaging
from desktop.packaging.signing.windows import nsis_hook

_LINUX = "x86_64-unknown-linux-gnu"
_MAC = "aarch64-apple-darwin"
_WINDOWS = "x86_64-pc-windows-msvc"
_FINGERPRINT = "A" * 40
_TEAM = "A1B2C3D4E5"
_TIMESTAMP = "https://timestamp.example.test/"
_SECRET = "provider stderr should stay private"


class CliCase:
    def __init__(self, monkeypatch, root):
        self.monkeypatch = monkeypatch
        self.root = root
        self.output = root / "candidates"
        self.payload = root / "payload"
        self.shell = root / "shell"
        self.cli = root / "tauri.js"
        self.shell.mkdir()
        self.cli.touch()
        self.commands = []
        self.failure = None
        self.fail_step = None
        self.include_uninstaller = True
        self.config = None
        self.tauri_env = None

    def arguments(self, target):
        return ["--target", target, "--payload", str(self.payload), "--shell", str(self.shell),
                "--output", str(self.output), "--tauri-cli", str(self.cli)]

    def prepare(self, target):
        version = self.payload / "versions" / "fixture"
        version.mkdir(parents=True)
        (self.payload / "CURRENT").write_text("fixture\n", encoding="utf-8")
        (version / "build.json").write_text(json.dumps({
            "schema": 1, "build_id": "fixture", "target": target, "version": "1.2.3", "python_version": "3.12.5",
        }), encoding="utf-8")
        for group in ("dashboard", "materials"):
            (version / group).mkdir()
            (version / group / "fixture").write_bytes(b"fixture")
        (version / "resources.json").write_text(json.dumps(inventory(version)), encoding="utf-8")

        if target == _MAC:
            binary = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"
            python, extension = "bin/python3.12", "extension.so"
        elif target == _WINDOWS:
            binary = b"MZ" + bytes(58) + b"\x40\x00\x00\x00PE\0\0\x64\x86"
            python, extension = "python.exe", "extension.pyd"
        else:
            binary = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00"
            python, extension = "bin/python3.12", "extension.so"
        suffix = ".exe" if target == _WINDOWS else ""
        for path in (
            *(self.payload / f"{name}{suffix}" for name in ("aiteam", "aiteam-app", "aiteam-host")),
            version / "python" / python,
            version / "python" / extension,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(binary)
            path.chmod(0o755)

    def run(self, target, *extra):
        self.monkeypatch.setattr(sys, "argv", ["desktop.packaging", *self.arguments(target), *extra])
        packaging.main()

    def enable_signing(self, target):
        if target == _MAC:
            keychain = self.root / "fake.keychain-db"
            keychain.touch()
            settings = {"MAC_IDENTITY": _FINGERPRINT, "MAC_TEAM_ID": _TEAM,
                        "MAC_KEYCHAIN": str(keychain), "MAC_NOTARY_PROFILE": "fixture"}
        elif target == _WINDOWS:
            tool = self.root / "signtool.exe"
            tool.touch()
            settings = {"WINDOWS_SIGNTOOL": str(tool), "WINDOWS_THUMBPRINT": _FINGERPRINT,
                        "WINDOWS_TIMESTAMP_URL": _TIMESTAMP}
        else:
            home = self.root / "gpg"
            home.mkdir()
            settings = {"LINUX_GNUPGHOME": str(home), "LINUX_FINGERPRINT": _FINGERPRINT}
        for name, value in settings.items():
            self.monkeypatch.setenv("AITEAM_SIGN_" + name, value)

    def _bundle(self, argv, env, cwd):
        target = argv[argv.index("--target") + 1]
        self.config = json.loads((cwd / "candidate.conf.json").read_text(encoding="utf-8"))
        self.tauri_env = env.copy()
        builds = Path(env["CARGO_TARGET_DIR"]) / target / "release" / "bundle"
        filenames = {"dmg": "fixture.dmg", "nsis": "fixture-setup.exe", "deb": "fixture.deb", "rpm": "fixture.rpm"}
        for fmt in packaging.TARGETS[target].formats:
            destination = builds / fmt / filenames[fmt]
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b"unsigned")
        if target == _MAC:
            resources = builds / "macos/AI Team OS.app/Contents/Resources"
            resources.mkdir(parents=True)
            shutil.copytree(cwd / "payload", resources / "payload")
            if self.config["bundle"]["macOS"]["signingIdentity"] != "-":
                (resources.parent / "signature").write_bytes(b"developer ID")
                (builds / "dmg/fixture.dmg").write_bytes(b"developer ID")
        elif target == _WINDOWS and "--no-sign" not in argv:
            if not self.include_uninstaller:
                (builds / "nsis/fixture-setup.exe").write_bytes(b"unsigned|signed")
                return
            config = self.config["bundle"]["windows"]["signCommand"]
            assert config["args"] == ["-B", "-P", "-m", "desktop.packaging.signing.windows_hook", "%1"]
            helper = builds / "aiteam-desktop.exe"
            helper.write_bytes(b"unsigned")
            nsis_hook(helper, env)
            uninstaller = Path(env["TEMP"]) / "nstA123.tmp"
            uninstaller.write_bytes(b"unsigned")
            nsis_hook(uninstaller, env)
            assert uninstaller.read_bytes() == b"unsigned|signed"
            nsis_hook(builds / "nsis/fixture-setup.exe", env)

    def dispatch(self, args, *, env=None, cwd=None, check=False, **_):
        argv = tuple(map(str, args))
        binary = Path(argv[0]).name
        verb = argv[1] if len(argv) > 1 else ""
        self.commands.append((binary, argv[1:]))
        assert check
        if self.fail_step == (binary, verb):
            raise subprocess.CalledProcessError(2, argv, stderr=_SECRET)

        output = b""
        if binary == "node" and argv[-1] == "--version":
            output = f"tauri-cli {packaging._CLI_VERSION}\n"
        elif binary == "node":
            self._bundle(argv, env, cwd)
        elif binary == "security":
            output = f'  1) {_FINGERPRINT} "Developer ID Application: Fixture ({_TEAM})"\n'.encode()
        elif binary == "codesign" and verb == "--force" and "--timestamp" in argv:
            assert argv[3] == _FINGERPRINT
            assert argv[argv.index("--options") + 1] == "runtime"
            with Path(argv[-1]).open("ab") as file:
                file.write(b"|developer ID")
        elif binary == "codesign" and verb == "--verify":
            path = Path(argv[-1])
            assert path.exists()
            if "-R" in argv:
                requirement = argv[argv.index("-R") + 1]
                assert _FINGERPRINT in requirement and _TEAM in requirement and "anchor apple" in requirement
                signature = path / "Contents/signature" if path.is_dir() else path
                assert b"developer ID" in signature.read_bytes()
        elif binary == "xcrun" and verb == "notarytool":
            assert Path(argv[3]).parent.name == "candidates"
            output = json.dumps({"status": self.failure or "Accepted"}).encode()
        elif binary == "xcrun" and argv[2] == "staple":
            with Path(argv[-1]).open("ab") as file:
                file.write(b"|stapled")
        elif binary == "signtool.exe" and verb == "sign":
            with Path(argv[-1]).open("ab") as file:
                file.write(b"|signed")
        elif binary == "signtool.exe" and verb == "verify":
            assert Path(argv[-1]).read_bytes().endswith(b"|signed")
        elif binary == "powershell.exe":
            assert env["AITEAM_SIGN_WINDOWS_THUMBPRINT"] == _FINGERPRINT
            assert Path(env["AITEAM_SIGN_WINDOWS_VERIFY_FILE"]).is_file()
            assert "TimeStamperCertificate" in argv[-1]
            if self.failure == "wrong-publisher":
                raise subprocess.CalledProcessError(1, argv, stderr=_SECRET)
        elif binary == "rpmsign":
            assert env["GNUPGHOME"] == str(self.root / "gpg")
            with Path(argv[-1]).open("ab") as file:
                file.write(b"|signed")
        elif binary == "rpmkeys" and "--checksig" in argv:
            assert Path(argv[-1]).read_bytes().endswith(b"|signed")
            output = b"    Header V4 RSA/SHA256 Signature, key ID aaaaaaaa: OK\n"
            if self.failure == "digest-only":
                output = b"    Payload SHA256 digest: OK\n"
        elif binary == "apt-ftparchive":
            output = b"Fixture metadata\n"
        elif binary == "createrepo_c":
            (cwd / "repodata").mkdir()
            (cwd / "repodata/repomd.xml").write_bytes(b"fixture metadata")
        elif binary == "gpg" and "--export" in argv:
            output = b"-----BEGIN PGP PUBLIC KEY BLOCK-----\nfixture\n"
        elif binary == "gpg" and "--output" in argv:
            Path(argv[argv.index("--output") + 1]).write_bytes(b"fixture signature")
        elif binary == "gpg" and "--verify" in argv:
            fingerprint = ("F" * 40) if self.failure == "wrong-key" else _FINGERPRINT
            output = f"[GNUPG:] VALIDSIG {fingerprint} 2026-01-01\n".encode()
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    def labels(self):
        return [(binary, args[0]) for binary, args in self.commands if args]


@pytest.fixture
def cli_case(monkeypatch, tmp_path):
    paths = {
        "HOME": tmp_path / "home",
        "USERPROFILE": tmp_path / "home",
        "TMPDIR": tmp_path,
        "TMP": tmp_path,
        "TEMP": tmp_path,
        "AITEAM_DATA_DIR": tmp_path / "aiteam",
        "AITEAM_DB_PATH": tmp_path / "aiteam" / "test.db",
        "CLAUDE_CONFIG_DIR": tmp_path / "claude",
        "CODEX_HOME": tmp_path / "codex",
    }
    for name, path in paths.items():
        monkeypatch.setenv(name, str(path))
    case = CliCase(monkeypatch, tmp_path)
    monkeypatch.setattr(packaging, "_require_native_host", lambda *_: None)
    monkeypatch.setattr(packaging.subprocess, "run", case.dispatch)
    return case


def test_release_requires_credentials_before_commands(monkeypatch, capsys, cli_case):
    monkeypatch.delenv("AITEAM_SIGN_LINUX_GNUPGHOME", raising=False)

    with pytest.raises(SystemExit) as denied:
        cli_case.run(_LINUX, "--signing", "release")

    assert denied.value.code == 1
    captured = capsys.readouterr()
    assert "AITEAM_SIGN_LINUX_GNUPGHOME" in captured.err
    assert not captured.out
    assert not cli_case.output.exists()
    assert not cli_case.commands


@pytest.mark.parametrize("target", [_MAC, _WINDOWS, _LINUX], ids=["macos", "windows", "linux"])
def test_default_build_has_no_release_credentials_or_signers(target, monkeypatch, cli_case):
    cli_case.prepare(target)
    monkeypatch.setenv("APPLE_CERTIFICATE", _SECRET)
    monkeypatch.setenv("TAURI_SIGNING_PRIVATE_KEY", _SECRET)
    monkeypatch.setenv("AITEAM_SIGN_WINDOWS_SIGNTOOL", _SECRET)

    paths = packaging.build(target=target, payload=cli_case.payload, shell=cli_case.shell,
                            output=cli_case.output, tauri_cli=cli_case.cli)

    assert len(paths) == len(packaging.TARGETS[target].formats)
    assert set(paths) == set(cli_case.output.iterdir())
    assert _SECRET not in cli_case.tauri_env.values()
    if target == _MAC:
        assert cli_case.config["bundle"]["macOS"]["signingIdentity"] == "-"
        assert all(args[args.index("--sign") + 1] == "-" for binary, args in cli_case.commands
                   if binary == "codesign" and "--sign" in args)
    else:
        assert [binary for binary, _ in cli_case.commands] == ["node", "node"]
        assert "--no-sign" in cli_case.commands[-1][1]


def test_macos_signs_payload_then_bundles_and_staples_the_published_dmg(cli_case, capsys):
    cli_case.prepare(_MAC)
    cli_case.enable_signing(_MAC)
    cli_case.run(_MAC, "--signing", "release")

    labels = cli_case.labels()
    bundle_index = next(i for i, pair in enumerate(labels) if pair[0] == "node" and i > 0)
    assert labels[1:bundle_index] == [("security", "find-identity")] + [("codesign", "--force")] * 5
    assert cli_case.config["bundle"]["macOS"] == {
        "signingIdentity": _FINGERPRINT, "hardenedRuntime": True, "minimumSystemVersion": "11.0",
    }
    assert [args[:2] for binary, args in cli_case.commands if binary == "xcrun"] == [
        ("notarytool", "submit"), ("stapler", "staple"), ("stapler", "validate"),
    ]
    assert labels[-2:] == [("hdiutil", "verify"), ("spctl", "--assess")]
    published = cli_case.output / "fixture.dmg"
    assert published.read_bytes() == b"developer ID|stapled"
    assert capsys.readouterr().out.strip() == str(published)


def test_windows_verifies_uninstaller_before_signing_setup(cli_case):
    cli_case.prepare(_WINDOWS)
    cli_case.enable_signing(_WINDOWS)
    cli_case.run(_WINDOWS, "--signing", "release")

    signing_requests = [args for tool, args in cli_case.commands if tool == "signtool.exe" and args[0] == "sign"]
    filenames = [Path(args[-1]).name for args in signing_requests]
    assert filenames == ["aiteam-app.exe", "aiteam-host.exe", "aiteam.exe", "extension.dll",
                         "python.exe", "aiteam-desktop.exe", "nstA123.exe", "fixture-setup.exe"]
    for arguments in signing_requests:
        assert arguments[1:-1] == ("/sha1", _FINGERPRINT, "/fd", "SHA256", "/tr", _TIMESTAMP, "/td", "SHA256")
    assert cli_case.labels()[-2:] == [("signtool.exe", "verify"), ("powershell.exe", "-NoProfile")]
    assert (cli_case.output / "fixture-setup.exe").read_bytes() == b"unsigned|signed"
    assert not (cli_case.payload / "aiteam.exe").read_bytes().endswith(b"|signed")


def test_linux_signs_rpm_before_indexing_and_verifies_both_repositories(cli_case):
    cli_case.prepare(_LINUX)
    cli_case.enable_signing(_LINUX)
    cli_case.run(_LINUX, "--signing", "release")

    tools = [tool for tool, _ in cli_case.commands]
    assert tools == ["node", "node", "gpg", "rpmsign", "rpmkeys", "rpmkeys", "gpg", "apt-ftparchive",
                     "apt-ftparchive", "gpg", "gpg", "gpg", "gpg", "createrepo_c", "gpg", "gpg"]
    output = cli_case.output
    assert (output / "fixture.rpm").read_bytes() == (output / "rpm-repo/fixture.rpm").read_bytes() == b"unsigned|signed"
    assert (output / "fixture.deb").read_bytes() == (output / "apt/fixture.deb").read_bytes() == b"unsigned"
    assert {str(path.relative_to(output)) for path in output.rglob("*") if path.is_file()} == {
        "fixture.deb", "fixture.rpm", "release-key.asc", "apt/fixture.deb", "apt/Packages", "apt/Release",
        "apt/InRelease", "apt/Release.gpg", "rpm-repo/fixture.rpm", "rpm-repo/repodata/repomd.xml",
        "rpm-repo/repodata/repomd.xml.asc",
    }


@pytest.mark.parametrize(("target", "failure", "excerpt"), [
    pytest.param(_MAC, "Invalid", "did not accept", id="notary-rejection"),
    pytest.param(_WINDOWS, "wrong-publisher", "publisher verification failed", id="publisher"),
    pytest.param(_WINDOWS, "missing-uninstaller", "did not verify an uninstaller", id="missing-uninstaller"),
    pytest.param(_LINUX, "digest-only", "lacks a verified signature", id="unsigned-rpm"),
    pytest.param(_LINUX, "wrong-key", "unexpected signing key", id="wrong-repo-key"),
    pytest.param(_LINUX, "createrepo", "RPM repository metadata failed", id="late-command"),
])
def test_signing_failure_never_announces_or_publishes_candidates(target, failure, excerpt, cli_case, capsys):
    cli_case.prepare(target)
    cli_case.enable_signing(target)
    cli_case.failure = failure
    cli_case.include_uninstaller = failure != "missing-uninstaller"
    if failure == "createrepo":
        cli_case.fail_step = ("createrepo_c", ".")

    with pytest.raises(SystemExit) as denied:
        cli_case.run(target, "--signing", "release")

    assert denied.value.code == 1
    captured = capsys.readouterr()
    assert excerpt in captured.err
    assert _SECRET not in captured.err
    assert not captured.out
    assert not cli_case.output.exists()
    assert not list(cli_case.root.glob(".desktop-build-*"))
    if failure == "Invalid":
        assert ("xcrun", "stapler") not in cli_case.labels()
    elif failure == "wrong-publisher":
        assert [tool for tool, _ in cli_case.commands].count("node") == 1
