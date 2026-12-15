"""Sign the RPM package and the APT and RPM repository metadata."""

import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..payload import PackagingError
from .common import ReleaseSigner, location, run, setting


@dataclass(frozen=True)
class LinuxSigner(ReleaseSigner):
    home: Path
    fingerprint: str

    @classmethod
    def from_env(cls, environment: Mapping[str, str]) -> "LinuxSigner":
        return cls(
            location(environment, "LINUX_GNUPGHOME", directory=True),
            setting(environment, "LINUX_FINGERPRINT", r"[0-9a-fA-F]{40}").upper(),
        )

    @staticmethod
    def _gpg(home: Path) -> list[str | Path]:
        return ["gpg", "--no-options", "--homedir", home, "--batch", "--no-tty"]

    def _sign_rpm(self, rpm: Path, work: Path, environment: dict[str, str], key: Path) -> None:
        run(
            "RPM package signing",
            ["rpmsign", "--define", "_signature gpg", "--define", f"_gpg_name {self.fingerprint}!",
             "--define", "_gpg_digest_algo sha256", "--define",
             "_gpg_sign_cmd_extra_args --batch --no-tty --pinentry-mode error", "--addsign", rpm],
            {**environment, "GNUPGHOME": str(self.home)},
        )
        database = work / "rpm-verification"
        database.mkdir()
        rpmkeys = ["rpmkeys", "--dbpath", database]
        run("RPM verification key import", [*rpmkeys, "--import", key], environment)
        result = run(
            "RPM package signature verification", [*rpmkeys, "--checksig", "--verbose", rpm], environment,
        ).decode(errors="replace")
        key_ids = self.fingerprint[-8:] + "|" + self.fingerprint[-16:]
        if not re.search(rf"\bSignature, key ID (?:{key_ids}): OK\s*$", result, re.IGNORECASE | re.MULTILINE):
            raise PackagingError("RPM package lacks a verified signature from the expected key")

    @staticmethod
    def _repository(package: Path, name: str) -> Path:
        repository = package.parent / name
        repository.mkdir()
        shutil.copy2(package, repository)
        return repository

    def _generate_apt_metadata(self, deb: Path, environment: dict[str, str]) -> Path:
        repository = self._repository(deb, "apt")
        index = run("APT package index", ["apt-ftparchive", "packages", "."], environment, cwd=repository)
        if not index.strip():
            raise PackagingError("APT package index is empty")
        (repository / "Packages").write_bytes(index)
        metadata = run("APT Release metadata", ["apt-ftparchive", "release", "."], environment, cwd=repository)
        if not metadata.strip():
            raise PackagingError("APT Release metadata is empty")
        release = repository / "Release"
        release.write_bytes(metadata)
        return release

    def _sign_metadata(
        self, meta: Path, output: Path, verifier: Path, environment: dict[str, str], *, clear: bool = False,
    ) -> None:
        mode = "--clearsign" if clear else "--detach-sign"
        run(
            "Linux repository metadata signing",
            [*self._gpg(self.home), "--pinentry-mode", "error", "--local-user", f"{self.fingerprint}!",
             "--digest-algo", "SHA256", "--armor", "--output", output, mode, meta],
            environment,
        )
        if not output.is_file() or not output.stat().st_size:
            raise PackagingError("Linux repository metadata signature is missing")
        verify = [*self._gpg(verifier), "--no-autostart", "--status-fd", "1", "--verify", output]
        if not clear:
            verify.append(meta)
        result = run("Linux repository metadata signature verification", verify, environment)
        fingerprints = re.findall(rb"^\[GNUPG:\] VALIDSIG ([A-Fa-f0-9]+) ", result, re.MULTILINE)
        if fingerprints != [self.fingerprint.encode()]:
            raise PackagingError("Linux repository metadata signature has an unexpected signing key")

    def finalize(
        self, candidates: dict[str, Path], stage: Path, code: tuple[Path, ...],
        bundle_dir: Path, environment: dict[str, str],
    ) -> None:
        work = stage.parent
        environment = {**environment, "LC_ALL": "C"}
        rpm, deb = candidates["rpm"], candidates["deb"]
        key = rpm.parent / "release-key.asc"
        public_key = run(
            "Linux release public key export", [*self._gpg(self.home), "--armor", "--export", self.fingerprint],
            environment,
        )
        if not public_key.startswith(b"-----BEGIN PGP PUBLIC KEY BLOCK-----"):
            raise PackagingError("Linux release public key was not exported")
        key.write_bytes(public_key)
        self._sign_rpm(rpm, work, environment, key)

        verifier = work / "gpg-verification"
        verifier.mkdir(mode=0o700)
        run("GPG verification key import", [*self._gpg(verifier), "--no-autostart", "--import", key], environment)
        release = self._generate_apt_metadata(deb, environment)
        self._sign_metadata(release, release.with_name("InRelease"), verifier, environment, clear=True)
        self._sign_metadata(release, release.with_suffix(".gpg"), verifier, environment)

        rpm_repository = self._repository(rpm, "rpm-repo")
        run("RPM repository metadata", ["createrepo_c", "."], environment, cwd=rpm_repository)
        repomd = rpm_repository / "repodata" / "repomd.xml"
        if not repomd.is_file() or not repomd.stat().st_size:
            raise PackagingError("RPM repository metadata is missing")
        self._sign_metadata(repomd, repomd.with_suffix(".xml.asc"), verifier, environment)
