"""Offline preparation and release commands with a temporary operator home."""

import os
from pathlib import Path

import pytest
from unit.desktop.fake_release_site import FakeReleaseSite
from unit.desktop.release_fixtures import candidate

from desktop.release import publish
from desktop.release.readback import Website
from desktop.release.s3 import S3

VERSION = "1.19.0-beta.1"
ACCOUNT = "a1" * 16
ENV = {
    "R2_ACCOUNT_ID": ACCOUNT,
    "R2_ACCESS_KEY_ID": FakeReleaseSite.access_key_id,
    "R2_SECRET_ACCESS_KEY": FakeReleaseSite.secret_access_key,
}
CONFIG = "".join(f"{name}={value}\n" for name, value in ENV.items())
SYSTEMS = ["--tested", "macos", "windows", "linux"]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for k in (*ENV, "AITEAM_DESKTOP_INVITE"):
        monkeypatch.delenv(k, raising=False)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    assert Path.home() == tmp_path
    monkeypatch.setattr(publish, "S3", lambda *_: pytest.fail("Unexpected connection"))


def config(text=CONFIG):
    path = Path.home() / ".config/cloudflare/ai-team-os-r2.env"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


def prepare(root, version):
    folder = candidate(root / version, version)
    notes = root / "notes.md"
    notes.write_text("修复更新。", encoding="utf-8")
    out = folder.parent / "feeds"
    assert publish.main([
        "prepare", str(folder), "--output", str(out), "--minimum-installer", VERSION, "--notes-file", str(notes),
    ]) == 0
    return folder, out / "rehearsal.json"


def test_prepare_needs_no_configuration_or_network(tmp_path, monkeypatch):
    monkeypatch.setenv("R2_ACCOUNT_ID", "invalid")
    folder, raw = prepare(tmp_path, VERSION)
    assert raw.is_file()
    assert not (Path.home() / ".config").exists()
    assert publish.main(["rehearse", str(folder), "--manifest", str(raw)]) != 0


def test_rollback_must_name_the_channel(capsys):
    for arguments in ([VERSION], ["rehearsal", VERSION]):
        with pytest.raises(SystemExit):
            publish.main(["rollback", *arguments])
        assert "stable" in capsys.readouterr().err


def assert_redacted(capsys):
    captured = capsys.readouterr()
    for value in (*ENV.values(), FakeReleaseSite.invite):
        assert value not in captured.out + captured.err


@pytest.mark.skipif(os.name != "posix", reason="The credential file needs POSIX permissions")
@pytest.mark.parametrize("reason", ["mode", "link", "duplicate", "missing", "extra", "invalid", "mixed", "unsafe"])
def test_credentials_must_be_complete_private_and_literal(monkeypatch, capsys, reason):
    monkeypatch.setenv("AITEAM_DESKTOP_INVITE", FakeReleaseSite.invite)
    path = config({
        "duplicate": CONFIG + f"R2_ACCOUNT_ID={ACCOUNT}\n",
        "missing": CONFIG.splitlines()[0],
        "extra": CONFIG + "X=bad\n",
        "invalid": CONFIG.replace(ACCOUNT, "invalid/example"),
        "unsafe": CONFIG.replace(ENV["R2_SECRET_ACCESS_KEY"], "$(echo not-a-secret)"),
    }.get(reason, CONFIG))
    if reason == "mode":
        path.chmod(0o644)
    if reason == "link":
        path.symlink_to(path.rename(path.with_suffix(".real")))
    if reason == "mixed":
        monkeypatch.setenv("R2_ACCOUNT_ID", ACCOUNT)
    assert publish.main(["rollback", "beta", VERSION]) == 1
    assert_redacted(capsys)


def use_loopback(monkeypatch, site):
    def connect(endpoint, bucket, access, secret):
        assert endpoint == f"https://{ACCOUNT}.r2.cloudflarestorage.com"
        assert bucket == site.bucket
        return S3(site.endpoint, bucket, access, secret)

    monkeypatch.setattr(publish, "S3", connect)
    monkeypatch.setattr(publish, "Website", lambda code: Website(code, origin=site.origin))


@pytest.mark.parametrize("source", ["environment", "file"])
def test_operator_can_prepare_rehearse_promote_and_withdraw(tmp_path, monkeypatch, capsys, source):
    if source == "file":
        if os.name != "posix":
            pytest.skip("Use the environment on Windows")
        config()
    else:
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("AITEAM_DESKTOP_INVITE", FakeReleaseSite.invite)
    with FakeReleaseSite() as site:
        use_loopback(monkeypatch, site)
        first = None
        for version in (VERSION, "1.19.0-beta.2"):
            folder, path = prepare(tmp_path, version)
            assert publish.main(["rehearse", str(folder), "--manifest", str(path)]) == 0
            assert publish.main(["promote", str(path), "--tested", "linux"]) == 1
            assert site.objects.get("update/beta.json") == first
            assert publish.main(["promote", str(path), *SYSTEMS]) == 0
            assert site.objects["update/beta.json"] == path.read_bytes()
            first = first or path.read_bytes()
        assert publish.main(["rollback", "beta", VERSION]) == 0
        assert site.objects["update/beta.json"] == first
        monkeypatch.setenv("AITEAM_DESKTOP_INVITE", site.invite + "x")
        assert publish.main(["rollback", "beta", VERSION]) == 1
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", site.secret_access_key + "x")
        assert publish.main(["rollback", "beta", VERSION]) == 1
        assert_redacted(capsys)
