"""The hooks Claude Code posts itself: which settings keep them from arriving, and whose an entry is."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiteam.hooks import http_hooks

URL = "http://127.0.0.1:8000/api/hooks/cc"


def _layers(tmp_path: Path, **files: dict) -> list[dict]:
    """The layers of a session whose settings files hold ``files``: managed, dropin, local, project, user."""
    places = {"managed": "managed/managed-settings.json", "dropin": "managed/managed-settings.d/10.json",
              "local": "work/.claude/settings.local.json", "project": "work/.claude/settings.json",
              "user": "config/settings.json"}
    for name, content in files.items():
        path = tmp_path / places[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")
    return http_hooks.settings_layers(tmp_path / "config", tmp_path / "work", managed=tmp_path / "managed")


def _sandbox(enabled: bool | None = None, domains: list[str] | None = None, **network) -> dict:
    return {"sandbox": {**({} if enabled is None else {"enabled": enabled}),
                        "network": {**({} if domains is None else {"allowedDomains": domains}), **network}}}


@pytest.mark.parametrize(("files", "reason"), [
    pytest.param({}, "", id="nothing-set"),
    pytest.param({"user": _sandbox(True)}, "sandbox", id="on"),
    pytest.param({"user": _sandbox(True), "project": _sandbox(False)}, "", id="project-turns-it-off"),
    pytest.param({"user": _sandbox(False), "local": _sandbox(True)}, "sandbox", id="local-turns-it-on"),
    pytest.param({"managed": _sandbox(True), "local": _sandbox(False)}, "sandbox", id="managed-wins"),
    pytest.param({"dropin": _sandbox(True), "local": _sandbox(False)}, "sandbox", id="managed-drop-in-wins"),
    pytest.param({"project": _sandbox(True), "user": _sandbox(domains=["127.0.0.1"])}, "", id="domains-merge"),
    pytest.param({"user": _sandbox(True, ["*"])}, "", id="every-domain"),
    pytest.param({"user": _sandbox(True, ["127.0.0.1:8000"])}, "", id="this-port"),
    pytest.param({"user": _sandbox(True, ["127.0.0.1:9000"])}, "sandbox", id="another-port"),
    pytest.param({"user": _sandbox(True, ["localhost"])}, "sandbox", id="another-name-for-it"),
    pytest.param({"user": {**_sandbox(True), "permissions": {"allow": ["WebFetch(domain:127.0.0.1)"]}}}, "",
                 id="webfetch-rule"),
    pytest.param({"user": _sandbox(True, httpProxyPort=3128)}, "", id="the-users-own-proxy"),
    pytest.param({"user": {"allowedHttpHookUrls": []}}, "allowlist", id="empty-allowlist"),
    pytest.param({"user": {"allowedHttpHookUrls": ["http://127.0.0.1:8000/*"]}}, "", id="allowlisted"),
    pytest.param({"user": {"allowedHttpHookUrls": ["https://a.example/*"]},
                  "project": {"allowedHttpHookUrls": ["*//127.0.0.1:*/api/hooks/cc"]}}, "", id="allowlists-merge"),
    pytest.param({"user": {"allowedHttpHookUrls": "http://127.0.0.1:8000/*", "sandbox": ["on"]}}, "",
                 id="settings-of-the-wrong-shape"),
])
def test_what_keeps_a_post_from_arriving(tmp_path, files, reason):
    assert http_hooks.blocked_by(_layers(tmp_path, **files), URL) == reason


@pytest.mark.parametrize(("version", "old"), [
    ("2.1.62", True), ("2.0.999", True), ("2.1.63", False), ("2.1.355", False), ("3.0.0", False), ("", False),
])
def test_the_first_release_with_http_hooks(version, old):
    assert http_hooks.too_old(version) is old


@pytest.mark.parametrize(("handler", "ours"), [
    ({"type": "http", "url": "http://127.0.0.1:9000/api/hooks/cc"}, True),
    ({"type": "http", "url": "http://127.0.0.1:8000/api/hooks/event"}, False),
    ({"type": "http", "url": "https://hooks.example.com/claude"}, False),
    ({"type": "http", "url": "http://[broken"}, False),
    ({"type": "command", "command": "curl http://127.0.0.1:8000/api/hooks/cc"}, False),
    ("http", False),
])
def test_an_entry_is_known_by_the_path_it_posts_to(handler, ours):
    assert http_hooks.is_ours(handler) is ours


def test_whoever_registered_them_reads_why_they_will_not_arrive(tmp_path, monkeypatch):
    monkeypatch.setattr(http_hooks, "_managed_folder", lambda: tmp_path / "managed")
    registered = {"hooks": {"Stop": [{"hooks": [{"type": "http", "url": URL}]}]}}
    assert http_hooks.undelivered(registered, tmp_path, "2.1.355") == {}
    assert "2.1.62" in http_hooks.undelivered({"hooks": {}}, tmp_path, "2.1.62")["zh"]
    (tmp_path / "settings.json").write_text(json.dumps(_sandbox(True)), encoding="utf-8")
    lines = http_hooks.undelivered(registered, tmp_path, "2.1.355")
    assert '"127.0.0.1"' in lines["zh"] and '"127.0.0.1"' in lines["en"]
