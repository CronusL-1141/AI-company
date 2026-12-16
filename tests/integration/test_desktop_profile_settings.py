"""Use the installed settings page, API and disk state to exercise both explicit recovery choices."""

import json
import os
import re

import pytest

from .test_desktop_released_install import VENDOR_HOOK, VENDOR_MCP, _adapter, _contents, _json, _seed_cc
from .test_desktop_released_install import released_install as released_install
from .test_packaged_desktop import PAYLOAD
from .test_packaged_desktop import payload as payload
from .test_packaged_desktop import program as program

BROWSER = os.environ.get("AITEAM_TEST_DESKTOP_BROWSER")
pytestmark = pytest.mark.skipif(not BROWSER or not PAYLOAD, reason="requires a verified payload and headless Chromium")
ADAPTER = "/api/settings/desktop/adapter"


def _operate(button, page, origin, expected):
    with page.expect_response(lambda response: response.url == origin + ADAPTER) as reply:
        button.click()
    assert reply.value.request.post_data_json == expected
    assert reply.value.ok, reply.value.status
    return reply.value.json()["data"]


def _profiles(page, program, cc, codex):
    root = page.locator("#desktop-root")
    root.select_option(str(cc))
    target = {"host": "cc", "root": str(cc)}
    trigger = page.get_by_role("button", name=re.compile("^(Disconnect|断开连接)$"))
    skipped = _operate(trigger, page, program.url, {**target, "action": "disconnect"})
    assert skipped["skipped"] and skipped["reason"] == "cc_prior_source_missing"

    dialog = page.get_by_role("dialog")
    page.get_by_role("button", name=re.compile("Disconnect without restoring the source|断开但不恢复源码")).click()
    assert str(cc) in dialog.inner_text()
    confirm = dialog.get_by_role("button", name=re.compile("Disconnect without restoring|确认断开"))
    changed = _operate(confirm, page, program.url, {**target, "action": "detach"})
    assert changed["changed"] and not changed["skipped"]

    page.locator("#desktop-host").select_option("codex")
    root.select_option(str(codex))
    page.get_by_role("button", name=re.compile("Forget this connection|忘记这个接入")).click()
    assert str(codex) in dialog.inner_text()
    confirm = dialog.get_by_role("button", name=re.compile("^(Forget connection|忘记接入)$"))
    expected = {"host": "codex", "root": str(codex), "action": "forget"}
    changed = _operate(confirm, page, program.url, expected)
    assert changed["changed"] and not changed["skipped"]


def _exercise(program, cc, codex):
    from playwright.sync_api import sync_playwright

    allowed = program.url + ADAPTER
    writes = []

    def restrict(route):
        request = route.request
        if request.url == allowed and request.method == "POST":
            writes.append(request.post_data_json["action"])
            route.continue_()
            return
        if request.url.startswith(program.url + "/") and request.method == "GET" and not request.url.startswith((
            program.url + "/api/releases/", program.url + "/api/settings/session-launch",
        )):
            route.continue_()
            return
        route.abort()

    with sync_playwright() as api:
        browser = api.chromium.launch(executable_path=BROWSER, headless=True, args=["--disable-background-networking"])
        try:
            page = browser.new_page(locale="en-US")
            page.set_default_timeout(20000)
            page.route("**/*", restrict)
            page.goto(program.url + "/settings")
            _profiles(page, program, cc, codex)
        finally:
            browser.close()
    assert writes == ["disconnect", "detach", "forget"]


def test_installed_settings_recover_one_missing_source_and_one_offline_profile(program, released_install):
    # Start the service before registering a competing launcher. The recovery scenario
    # begins with a running desktop, which then takes over the released installation.
    assert program.window("--install")["ok"]
    cc, codex = program.home / "迁移的 Claude", program.home / "离线的 Codex"
    settings, config = _seed_cc(program, released_install, cc)
    codex.mkdir()
    assert _adapter(program, "cc", cc, "connect")["changed"]
    assert _adapter(program, "codex", codex, "connect", "--hooks-only")["changed"]
    released_install.source.rename(released_install.source.with_name("离线源码"))
    moved = codex.rename(codex.with_name("外置盘"))
    protected = _contents(moved)

    _exercise(program, cc, codex)

    assert not codex.exists() and _contents(moved) == protected
    assert _json(config)["mcpServers"] == {"vendor": VENDOR_MCP}
    # A group in the original settings can retain its matcher without any registered handler.
    hooks = _json(settings)["hooks"]
    assert hooks["SessionStart"][0]["hooks"] == [VENDOR_HOOK]
    assert [handler for groups in hooks.values() for group in groups for handler in group["hooks"]] == [VENDOR_HOOK]
    state = json.loads(program.run("aiteam-app", "adapter", "status", "--json"))
    assert state["installed"] and not {str(cc), str(codex)}.intersection(row["root"] for row in state["hosts"])
    assert json.loads(program.run("aiteam-app", "service", "stop", "--json"))["paused"]
