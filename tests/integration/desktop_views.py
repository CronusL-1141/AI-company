"""Observe the production event stream while two independent browser contexts operate the task wall."""

from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager

import httpx

from .desktop_webkit import observer

PROJECT = "Desktop shared project"
CREATED = "cross-view-created"
RENAMED = "cross-view-renamed"
_TIMEOUT = 20_000


class Wall:
    def __init__(self, browser, origin: str):
        self.events = []
        self.subscribed = False
        self.page = browser.new_page(locale="en-US")
        self.page.on("websocket", lambda ws: ws.on("framereceived", self._event))
        self.page.route("**/*", lambda route: _route(route, origin))
        self.page.goto(origin + "/tasks")
        self.page.get_by_text(PROJECT, exact=True).first.wait_for(timeout=_TIMEOUT)
        deadline = time.monotonic() + 10
        while not self.subscribed and time.monotonic() < deadline:
            self.page.wait_for_timeout(50)
        assert self.subscribed

    def _event(self, frame):
        message = json.loads(frame)
        if message.get("action") == "subscribe" and message.get("detail") == "*":
            self.subscribed = True
        if message.get("type") == "event" and message["event_type"].startswith("task."):
            self.events.append((message["event_type"], message["data"].get("task_id")))

    def _click(self, labels, root=None):
        (root or self.page).get_by_role("button", name=re.compile(f"^(?:{labels})$")).click(timeout=_TIMEOUT)

    def card(self, title):
        return self.page.locator(f'[aria-label="{title}"]')

    def create(self):
        self._click("Create Task|创建任务")
        dialog = self.page.get_by_role("dialog")
        dialog.locator("#task-title").fill(CREATED)
        with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/tasks")) as posted:
            self._click("Submit|提交", dialog)
        assert posted.value.ok, posted.value.status
        return posted.value.json()["data"]["id"]

    def rename(self):
        self.card(CREATED).click(timeout=_TIMEOUT)
        dialog = self.page.get_by_role("dialog")
        self._click("Edit task|编辑任务", dialog)
        dialog.locator("#edit-title").fill(RENAMED)
        self._click("Save|保存", dialog)
        dialog.get_by_text(RENAMED, exact=True).first.wait_for(timeout=_TIMEOUT)
        self.page.keyboard.press("Escape")
        dialog.wait_for(state="hidden", timeout=_TIMEOUT)

    def complete(self):
        self.card(RENAMED).click(timeout=_TIMEOUT)
        dialog = self.page.get_by_role("dialog")
        with self.page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/complete")) as changed:
            self._click("Mark complete|标记完成", dialog)
        assert changed.value.ok, changed.value.status
        self.page.keyboard.press("Escape")
        dialog.wait_for(state="hidden", timeout=_TIMEOUT)

    def verify_completed(self, task_id):
        self.card(RENAMED).wait_for(state="hidden", timeout=_TIMEOUT)
        self.page.get_by_role("button", name=re.compile(r"Completed 1|已完成 1")).click(timeout=_TIMEOUT)
        self.page.locator(f'button[title="{RENAMED}"]').wait_for(timeout=_TIMEOUT)
        assert self.events == [(kind, task_id) for kind in (
            "task.created", "task.updated", "task.status_changed", "task.completed",
        )], self.events


def _route(route, origin: str):
    request = route.request
    url = request.url
    if not url.startswith(origin + "/") or url.startswith((
        origin + "/api/settings/session-launch", origin + "/api/releases/", origin + "/api/session-launches",
    )):
        route.abort()
        return
    if request.method in ("GET", "HEAD") or re.fullmatch(
        r"/api/(?:projects/[a-zA-Z0-9_-]+/tasks|tasks/[a-zA-Z0-9_-]+(?:/complete)?)", url[len(origin):]
    ):
        route.continue_()
    else:
        route.abort()


@contextmanager
def open_walls(executable: str, origin: str):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as api:
        browser = api.chromium.launch(
            executable_path=executable, headless=True, args=["--disable-background-networking"],
        )
        try:
            yield Wall(browser, origin), Wall(browser, origin)
        finally:
            browser.close()


def exercise(program, executable: str):
    with httpx.Client(base_url=program.url, trust_env=False, timeout=15) as client:
        client.post("/api/projects", json={"name": PROJECT, "root_path": str(program.work)}).raise_for_status()
    with open_walls(executable, program.url) as (left, right), observer(program) as observe:
        key = left.create()
        observe("CREATED")
        right.card(CREATED).wait_for(timeout=_TIMEOUT)
        right.rename()
        observe("RENAMED")
        left.card(RENAMED).wait_for(timeout=_TIMEOUT)
        left.complete()
        right.verify_completed(key)
        left.verify_completed(key)
        observe("COMPLETED")
        print("Two UI contexts, one delivery of each committed change, both completed lists")
    return key
