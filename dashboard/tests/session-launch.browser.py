"""Run the built Dashboard against isolated launch routes and real SQLite.

From the repository root after building the Dashboard, run with PYTHONPATH=src.
Chrome talks only to intercepted requests. The window backend cannot spawn a host.
"""

import argparse
import asyncio
import os
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from aiteam.api import deps, launch_arrivals, settings_file
from aiteam.api.local_boundary import LocalBoundaryMiddleware
from aiteam.api.routes import session_launch
from aiteam.api.session_launch import files, settings, windows
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import LaunchOutcome, SessionLaunch

ORIGIN = "http://dashboard-fixture.invalid"
FIRST_MESSAGE = '  Review <b>this</b> fixture.\nInclude the literal $ fixture.  \n'


class DashboardFixture:
    def __init__(self, build, lang, directory, scenario):
        self.build = build
        self.lang = lang
        self.directory = directory
        self.scenario = scenario
        self.saved = []
        self.posts = []
        self.detail_reads = []
        self.receipts = []
        self.cwd = str(directory / "项目 directory")
        self.account = str(directory / "new configuration")
        self.repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{directory / 'test.db'}")

    @asynccontextmanager
    async def lifespan(self, _app):
        repo = self.repo
        await repo.init_db()
        try:
            project = await repo.create_project(name="Launch fixture project", root_path=self.cwd)
            task = await repo.create_task(None, "Launch fixture task", project_id=project.id)
            self.project = project.model_dump(mode="json")
            self.task = task.model_dump(mode="json")
            await asyncio.to_thread(settings_file.update_config, {"language_mode": self.lang})
            settings.start({}, "platform_unsupported" if self.scenario == "unsupported" else None)
            await launch_arrivals.start(repo)
            if self.scenario == "project":
                for _ in range(2):
                    await SessionLaunchStore(repo.db_url).create(SessionLaunch(
                        host="codex", prompt="Seed", project_id=project.id, cwd=self.cwd,
                        status="arrived", session_id=str(uuid4()),
                    ))
            yield
        finally:
            await get_engine(repo.db_url).dispose()

    async def availability(self):
        if self.scenario == "probe-timeout":
            return {"orca": "orca_probe_timeout", "terminal": None, "manual": None}
        if self.scenario == "task":
            return {"orca": "platform_unsupported", "terminal": "terminal_unavailable", "manual": None}
        return {"orca": "orca_not_running", "terminal": None, "manual": None}

    async def open_window(self, row, folder, *, focus):
        assert focus and row.cwd == self.cwd
        assert (folder / "prompt.txt").read_bytes().endswith(("\n" + FIRST_MESSAGE).encode())
        if self.scenario == "probe-timeout":
            return LaunchOutcome(status="failed", reason="orca_probe_timeout")
        if self.scenario == "task":
            return LaunchOutcome(status="manual", actual_where="manual", detail={"command": "sh 'fixture.command'"})
        assert self.scenario == "project"
        return LaunchOutcome(
            status="opened", actual_where="terminal", detail={"fallback_reason": "orca_dir_unregistered"},
        )

    @contextmanager
    def connected(self):
        Path(self.cwd).mkdir()
        Path(self.account).mkdir()
        app = FastAPI(lifespan=self.lifespan)
        app.add_middleware(LocalBoundaryMiddleware, extra_hosts=["dashboard-fixture.invalid"])
        app.include_router(session_launch.router)
        app.dependency_overrides[deps.get_repository] = lambda: self.repo
        with (
            patch.dict(os.environ, {"HOME": str(self.directory), "AITEAM_DATA_DIR": str(self.directory)}, clear=True),
            patch.object(files, "os_data_dir", return_value=self.directory),
            patch.object(settings_file, "os_data_dir", return_value=self.directory),
            patch.object(windows, "open_window", self.open_window),
            patch.object(windows, "availability", self.availability),
            TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client,
        ):
            self.client = client
            yield self

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if not request.url.startswith(f"{ORIGIN}/"):
            route.abort()
        elif path.startswith("/api/"):
            route.fulfill(**self.api(path, request.method, parse_qs(url.query), request.post_data_json))
        else:
            asset = self.build / unquote(path.lstrip("/"))
            if asset.is_file() and asset.resolve().is_relative_to(self.build.resolve()):
                route.fulfill(path=str(asset))
            elif not asset.suffix:
                route.fulfill(path=str(self.build / "index.html"))
            else:
                route.fulfill(status=204)

    def api(self, path, method, params, body):
        if path == "/api/settings/session-launch" or path.startswith("/api/session-launches"):
            response = self.client.request(method, path, params=params, json=body)
            if method == "PUT":
                self.saved.append(body)
            if method == "POST":
                self.posts.append(body)
                if response.is_success:
                    self.receipts.append(response.json()["data"])
            if path.startswith("/api/session-launches/"):
                self.detail_reads.append(path.rsplit("/", 1)[-1])
            return {"status": response.status_code, "json": response.json()}

        # Unrelated Dashboard widgets have no access to the developer's environment.
        project_id = self.project["id"]
        task_id = self.task["id"]
        fixtures = {
            "/api/settings/language": {"mode": self.lang, "effective": self.lang, "source": "dashboard"},
            "/api/settings/wake-push": {
                "hosts": {host: {
                    "available": True, "enabled": False, "live": False, "health": "idle",
                    "unavailable_reason": "", "attempts_24h": 0, "stages_24h": {}, "reasons_24h": {},
                } for host in ("claude-code", "codex")},
                "changes": [], "window_hours": 24,
            },
            "/api/notices/summary": {"notices": 0, "briefings": 0, "tasks": 0, "total": 0, "top": None},
            "/api/health": {"status": "healthy", "version": "fixture"},
            "/api/sync/nodes": {"role": "standalone", "node_id": "", "nodes": [], "center_url": ""},
            "/api/models/default": {"data": {"model": ""}},
            "/api/projects": {"data": [self.project], "total": 1},
            f"/api/projects/{project_id}": {"data": self.project},
            f"/api/projects/{project_id}/summary": {"status": "active", "top_tasks": [], "sessions": []},
            f"/api/projects/{project_id}/session-runs": {
                "items": [], "total": 0, "next_cursor": None, "complete": True,
            },
            f"/api/projects/{project_id}/task-wall": {
                "wall": {"short": [self.task], "mid": [], "long": []},
                "stats": {"total": 1, "by_priority": {"medium": 1}, "by_status": {"pending": 1}, "avg_score": 0},
            },
            f"/api/tasks/{task_id}": {"data": self.task},
            f"/api/tasks/{task_id}/subtasks": {"data": {"parent_id": task_id, "subtasks": [], "total": 0}},
        }
        return {"json": fixtures.get(path, {"data": [], "items": [], "total": 0})}


def project_and_settings(page, fixture):
    # Turn off agent launches before opening a session through the Dashboard.
    page.goto(f"{ORIGIN}/settings")
    switch = page.get_by_role("switch", name="Allow agents to launch new sessions")
    expect(switch).to_have_attribute("aria-checked", "true")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "false")
    assert fixture.saved == [{"agent_enabled": False}], fixture.saved
    counts = page.get_by_role("group", name="Launches in the last 24 hours")
    expect(counts.get_by_role("heading")).to_have_text("Launches in the last 24 hours 2")
    arrived = counts.get_by_text("Arrived", exact=True).locator("..")
    expect(arrived.get_by_role("definition")).to_have_text("2")

    # When the user launches Codex from a project, the project path and exact message are sent.
    page.goto(f"{ORIGIN}/projects/{fixture.project['id']}")
    page.get_by_role("button", name="Launch session", exact=True).click()
    form = page.get_by_role("dialog", name="Launch session")
    expect(form.get_by_label("Working directory")).to_have_value(fixture.cwd)
    trust_hint = form.get_by_text("If this host account has yet to trust the directory", exact=False)
    expect(trust_hint).to_be_visible()
    assert not fixture.posts
    form.get_by_label("First message").fill(FIRST_MESSAGE)
    form.get_by_role("button", name="Launch session", exact=True).click()

    # Then an open window is identified distinctly from a session arrival.
    expect(form.get_by_text("Window opened", exact=True)).to_be_visible()
    expect(form.get_by_text("Waiting for the session to arrive", exact=False)).to_be_visible()
    expect(trust_hint).not_to_be_visible()
    expect(form.get_by_text("outside its projects", exact=False)).to_be_visible()
    assert fixture.receipts[0]["source"] == "local"
    assert fixture.posts == [{
        "host": "codex", "cwd": fixture.cwd, "prompt": FIRST_MESSAGE, "where": "auto", "focus": True,
    }]


def task_and_record(page, fixture):
    # Given a task rooted in a registered project.
    page.goto(f"{ORIGIN}/tasks")
    page.get_by_role("button", name=fixture.task["title"], exact=True).click()
    page.get_by_role("dialog", name=fixture.task["title"]).get_by_role("button", name="拉起会话").click()
    form = page.get_by_role("dialog", name="拉起会话")
    expect(form.get_by_label("工作目录")).to_have_value(fixture.cwd)
    form.get_by_label("宿主").select_option("claude_code")
    form.get_by_label("第一句话").fill(FIRST_MESSAGE)
    form.get_by_text("启动选项", exact=True).click()
    form.get_by_label("配置目录").fill(str(fixture.directory / "missing"))
    form.get_by_role("button", name="拉起会话", exact=True).click()
    # A refused configuration directory leaves the draft available to correct.
    expect(form.get_by_role("alert")).to_contain_text("指定的配置目录不存在")
    expect(form.get_by_label("第一句话")).to_have_value(FIRST_MESSAGE)
    form.get_by_label("配置目录").fill(fixture.account)
    form.get_by_label("模型").fill("opus[test]")
    form.get_by_role("button", name="拉起会话", exact=True).click()

    # Then the task ID is sent, and the returned manual command is shown without running it.
    expect(form.get_by_text("sh 'fixture.command'", exact=True)).to_be_visible()
    form.get_by_role("button", name="复制命令", exact=True).click()
    expect(form.get_by_role("button", name="已复制", exact=True)).to_be_visible()
    assert page.evaluate("window.fixtureClipboard") == "sh 'fixture.command'"
    assert fixture.posts[-1] == {
        "host": "claude_code", "cwd": fixture.cwd, "prompt": FIRST_MESSAGE, "where": "auto",
        "focus": True, "task_id": fixture.task["id"], "model": "opus[test]", "account_dir": fixture.account,
    }, fixture.posts

    # Reading the record fetches its details, with both provenance and original text.
    assert fixture.receipts[0]["task_id"] == fixture.task["id"]
    page.goto(f"{ORIGIN}/settings")
    expect(page.get_by_text("当前平台不支持此方式。", exact=True)).to_be_visible()
    page.get_by_label("按状态筛选").select_option("opened")
    expect(page.get_by_text("没有符合条件的拉起记录。")).to_be_visible()
    page.get_by_label("按状态筛选").select_option("manual")
    page.get_by_role("button", name="查看拉起记录", exact=False).click()
    detail = page.get_by_role("dialog", name="拉起记录")
    expect(detail.get_by_text("本机入口", exact=True)).to_be_visible()
    expect(detail.get_by_text("Review <b>this</b> fixture.", exact=False)).to_be_visible()
    expect(detail.get_by_text("sh 'fixture.command'", exact=True)).to_be_visible()
    assert fixture.detail_reads == [fixture.receipts[0]["id"]]


def probe_timeout(page, fixture):
    page.goto(f"{ORIGIN}/settings")
    expect(page.get_by_text("检查 Orca 超时，请稍后重试。", exact=True)).to_be_visible()
    expect(page.get_by_text("Orca 未运行。", exact=True)).to_have_count(0)
    page.goto(f"{ORIGIN}/projects/{fixture.project['id']}")
    page.get_by_role("button", name="拉起会话", exact=True).click()
    form = page.get_by_role("dialog", name="拉起会话")
    form.get_by_label("第一句话").fill(FIRST_MESSAGE)
    form.get_by_role("button", name="拉起会话", exact=True).click()
    expect(form.get_by_text("检查 Orca 超时。尚未开窗，请稍后重试或选择终端。", exact=True)).to_be_visible()
    assert len(fixture.posts) == 1 and fixture.posts[0]["where"] == "auto"
    assert fixture.receipts[0]["reason"] == "orca_probe_timeout"


def unsupported_platform(page, fixture):
    # Given the API reports an unsupported platform, the form explains why and never submits.
    page.goto(f"{ORIGIN}/projects/{fixture.project['id']}")
    page.get_by_role("button", name="Launch session", exact=True).click()
    form = page.get_by_role("dialog", name="Launch session")
    expect(form.get_by_role("alert")).to_contain_text("This platform does not support session launch")
    form.get_by_label("First message").fill(FIRST_MESSAGE)
    expect(form.get_by_role("button", name="Launch session", exact=True)).to_be_disabled()
    assert not fixture.posts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, default=Path(__file__).resolve().parents[1] / "dist")
    parser.add_argument("--scenario", choices=("project", "task", "unsupported", "probe-timeout"))
    args = parser.parse_args()
    assert (args.build / "index.html").is_file()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, channel="chrome", args=["--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        for name, lang, width, scenario in (
            ("project", "en", 1440, project_and_settings), ("task", "zh", 390, task_and_record),
            ("unsupported", "en", 390, unsupported_platform),
            ("probe-timeout", "zh", 390, probe_timeout),
        ):
            if args.scenario and name != args.scenario:
                continue
            with TemporaryDirectory() as tmp:
                fixture = DashboardFixture(args.build, lang, Path(tmp).resolve(), name)
                with fixture.connected():
                    context = browser.new_context(
                        service_workers="block", viewport={"width": width, "height": 960}, locale=lang,
                    )
                    context.add_init_script("""
                        Object.defineProperty(navigator, 'clipboard', {
                            value: { writeText: async (text) => { window.fixtureClipboard = text; } }
                        });
                    """)
                    context.route_web_socket("**/*", lambda _socket: None)
                    context.route("**/*", fixture.route)
                    page = context.new_page()
                    page.set_default_timeout(4000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    scenario(page, fixture)
                    assert not errors, errors
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Horizontal overflow"
                    print(f"{name} ({lang}, {width}px): passed")
                    context.close()
        browser.close()


if __name__ == "__main__":
    main()
