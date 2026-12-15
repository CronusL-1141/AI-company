"""Sign macOS resources before Tauri seals the application and disk image."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..payload import PackagingError
from .common import ReleaseSigner, location, run, setting


@dataclass(frozen=True)
class MacSigner(ReleaseSigner):
    identity: str
    team: str
    keychain: Path
    notary_profile: str

    @classmethod
    def from_env(cls, environment: Mapping[str, str]) -> "MacSigner":
        return cls(
            setting(environment, "MAC_IDENTITY", r"[0-9a-fA-F]{40}").upper(),
            setting(environment, "MAC_TEAM_ID", r"[0-9A-Z]{10}"),
            location(environment, "MAC_KEYCHAIN"),
            setting(environment, "MAC_NOTARY_PROFILE", r"[A-Za-z0-9_][A-Za-z0-9_.-]*"),
        )

    @property
    def requirement(self) -> str:
        return (
            "anchor apple generic"
            " and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
            " and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
            f' and certificate leaf[subject.OU] = "{self.team}"'
            f' and certificate leaf = H"{self.identity}"'
        )

    def prepare(
        self, stage: Path, code: tuple[Path, ...], config: dict, environment: dict[str, str],
    ) -> None:
        identities = run(
            "macOS signing identity check",
            ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning", self.keychain],
            environment,
        ).decode(errors="replace")
        valid = rf'^\s*\d+\) {self.identity} "Developer ID Application: [^"\n]+ \({self.team}\)"\s*$'
        if not re.search(valid, identities, flags=re.MULTILINE):
            raise PackagingError("expected macOS Developer ID Application identity is unavailable")
        for path in code:
            run(
                "macOS payload code signing",
                ["/usr/bin/codesign", "--force", "--sign", self.identity, "--keychain", self.keychain,
                 "--options", "runtime", "--timestamp", stage / "payload" / path],
                environment,
            )
        macos = config["bundle"]["macOS"]
        macos["signingIdentity"] = self.identity
        macos["hardenedRuntime"] = True

    def _verify_app(self, app: Path, code: tuple[Path, ...], environment: dict[str, str]) -> None:
        payload = app / "Contents" / "Resources" / "payload"
        for path in (*(payload / path for path in code), app):
            run(
                "macOS application code verification",
                ["/usr/bin/codesign", "--verify", "--deep", "--strict", "-R", self.requirement, path],
                environment,
            )

    def finalize(
        self, candidates: dict[str, Path], stage: Path, code: tuple[Path, ...],
        bundle_dir: Path, environment: dict[str, str],
    ) -> None:
        self._verify_app(bundle_dir / "macos" / "AI Team OS.app", code, environment)
        dmg = candidates["dmg"]
        verify = ["/usr/bin/codesign", "--verify", "--strict", "-R", self.requirement, dmg]
        run("macOS disk image signature verification", verify, environment)
        response = run(
            "macOS disk image notarization",
            ["/usr/bin/xcrun", "notarytool", "submit", dmg, "--keychain", self.keychain,
             "--keychain-profile", self.notary_profile, "--wait", "--timeout", "30m", "--output-format", "json"],
            environment,
        )
        try:
            result = json.loads(response)
        except ValueError:
            raise PackagingError("macOS notarization returned an invalid response") from None
        if not isinstance(result, dict) or result.get("status") != "Accepted":
            raise PackagingError("macOS notarization did not accept the disk image")
        run("macOS ticket stapling", ["/usr/bin/xcrun", "stapler", "staple", dmg], environment)
        run("macOS ticket verification", ["/usr/bin/xcrun", "stapler", "validate", dmg], environment)
        run("macOS final disk image signature verification", verify, environment)
        run("macOS disk image integrity verification", ["/usr/bin/hdiutil", "verify", dmg], environment)
        run(
            "macOS Gatekeeper verification",
            ["/usr/sbin/spctl", "--assess", "--type", "open", "--context", "context:primary-signature", dmg],
            environment,
        )
