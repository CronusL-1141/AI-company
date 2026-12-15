"""Sign Windows application code and verify the publisher and RFC 3161 timestamp."""

import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..payload import PackagingError
from .common import ENV_PREFIX, ReleaseSigner, location, run, setting

_BUILD_TEMP = ENV_PREFIX + "WINDOWS_BUILD_TEMP"
_THUMBPRINT = ENV_PREFIX + "WINDOWS_THUMBPRINT"
_VERIFY_FILE = ENV_PREFIX + "WINDOWS_VERIFY_FILE"
_UNINSTALLER = "uninstaller.exe"
_VERIFY_AUTHENTICODE = f"""
$signature = Get-AuthenticodeSignature -LiteralPath $env:{_VERIFY_FILE} -ErrorAction Stop
if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
    $signature.SignerCertificate.Thumbprint -ne $env:{_THUMBPRINT} -or
    $null -eq $signature.TimeStamperCertificate) {{
    exit 1
}}
"""


@dataclass(frozen=True)
class WindowsSigner(ReleaseSigner):
    thumbprint: str
    timestamp_url: str
    signtool: Path

    @classmethod
    def from_env(cls, environment: Mapping[str, str]) -> "WindowsSigner":
        thumbprint = setting(environment, "WINDOWS_THUMBPRINT", r"[0-9a-fA-F]{40}").upper()
        timestamp_url = setting(environment, "WINDOWS_TIMESTAMP_URL", r"[!-~]+")
        try:
            url = urlsplit(timestamp_url)
        except ValueError:
            raise PackagingError("invalid release signing setting AITEAM_SIGN_WINDOWS_TIMESTAMP_URL") from None
        if url.scheme != "https" or not url.hostname or "@" in url.netloc or url.query or url.fragment:
            raise PackagingError("expected an HTTPS RFC 3161 signing URL without credentials, query or fragment")
        return cls(thumbprint, timestamp_url, location(environment, "WINDOWS_SIGNTOOL"))

    def verify(self, path: Path, environment: dict[str, str]) -> None:
        run(
            "Windows signature and timestamp verification",
            [self.signtool, "verify", "/pa", "/all", "/tw", path],
            environment,
        )
        run(
            "Windows publisher verification",
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _VERIFY_AUTHENTICODE],
            {**environment, _VERIFY_FILE: str(path), _THUMBPRINT: self.thumbprint},
        )

    def _sign(self, path: Path, environment: dict[str, str]) -> None:
        run(
            "Windows Authenticode signing",
            [self.signtool, "sign", "/sha1", self.thumbprint, "/fd", "SHA256", "/tr", self.timestamp_url,
             "/td", "SHA256", path],
            environment,
        )
        self.verify(path, environment)

    def sign_code(self, path: Path, environment: dict[str, str]) -> None:
        if path.suffix.lower() in {".exe", ".dll"}:
            self._sign(path, environment)
            return
        # PowerShell's Authenticode SIP selection needs a recognized extension.
        with tempfile.TemporaryDirectory(prefix=".authenticode-", dir=path.parent) as temporary:
            extension = ".exe" if path.suffix.lower() == ".tmp" else ".dll"
            copy = Path(temporary) / path.with_suffix(extension).name
            shutil.copy2(path, copy)
            self._sign(copy, environment)
            copy.replace(path)

    def prepare(
        self, stage: Path, code: tuple[Path, ...], config: dict, environment: dict[str, str],
    ) -> None:
        for path in sorted(code):
            self.sign_code(stage / "payload" / path, environment)

        scratch = stage.parent / "nsis-signing"
        scratch.mkdir()
        source = Path(__file__).resolve().parents[3]
        environment.update({
            _BUILD_TEMP: str(scratch),
            _THUMBPRINT: self.thumbprint,
            ENV_PREFIX + "WINDOWS_TIMESTAMP_URL": self.timestamp_url,
            ENV_PREFIX + "WINDOWS_SIGNTOOL": str(self.signtool),
            "TAURI_WINDOWS_SIGNTOOL_PATH": str(self.signtool),
            "PYTHONPATH": os.pathsep.join(map(str, (source, source / "src"))),
            "TEMP": str(scratch),
            "TMP": str(scratch),
        })
        config["bundle"]["windows"]["signCommand"] = {
            "cmd": Path(sys.executable).as_posix(),
            "args": ["-B", "-P", "-m", "desktop.packaging.signing.windows_hook", "%1"],
        }

    def sign_nsis_input(self, path: Path, scratch: Path, environment: dict[str, str]) -> None:
        path = path.resolve(strict=True)
        receipt = scratch / _UNINSTALLER
        if path.suffix.lower() == ".tmp":
            # makensis !uninstfinalize supplies an nst*.tmp under its TEMP directory.
            if path.parent != scratch or not re.fullmatch(r"nst[0-9a-f]+\.tmp", path.name, re.IGNORECASE):
                raise PackagingError("unexpected Windows NSIS temporary signing input")
            if receipt.exists():
                raise PackagingError("unexpected second Windows NSIS uninstaller")
            self.sign_code(path, environment)
            shutil.copy2(path, receipt)
            return
        if path.name.endswith("-setup.exe") and not receipt.is_file():
            raise PackagingError("Windows NSIS uninstaller was not signed before the installer")
        self.sign_code(path, environment)

    def finalize(
        self, candidates: dict[str, Path], stage: Path, code: tuple[Path, ...],
        bundle_dir: Path, environment: dict[str, str],
    ) -> None:
        receipt = stage.parent / "nsis-signing" / _UNINSTALLER
        if not receipt.is_file():
            raise PackagingError("Windows NSIS signing did not verify an uninstaller")
        self.verify(candidates["nsis"], environment)


def nsis_hook(path: Path, environment: dict[str, str]) -> None:
    signer = WindowsSigner.from_env(environment)
    scratch = location(environment, "WINDOWS_BUILD_TEMP", directory=True)
    signer.sign_nsis_input(path, scratch.resolve(strict=True), environment)
