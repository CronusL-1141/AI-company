"""Playwright acceptance of the live pages, against production routes on an isolated on-disk SQLite.

- Activity on one project: an event another project pushes never shows; the service's answer does.
- The connection cut and back: the Activity page reads its polled reports again at once.
- A task card: a wait on the user is rose, a stopped executor amber, progress grey, light and dark.
- Agent Live: a long MCP tool name in a member's latest step leaves how long ago inside the card,
  the whole step on hover.

No shared API or database, account capture or real model execution is used. The page's push
connection is played by the test. Screenshots go to test-screenshots/.
PYTHONPATH=src python3 dashboard/tests/live-pages.browser.py   (DASHBOARD_TEST_BUILD: another build)
"""

import asyncio
import functools
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from aiteam.api import deps
from aiteam.api.app import create_app
from aiteam.api.contract import CONTRACT_WINDOW
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.clock import utc_now
from aiteam.loop.task_wall_engine import TaskWallEngine
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.repository import StorageRepository
from aiteam.types import AgentStatus, NodeRole, Overview, SyncNodes

ROOT = Path(__file__).resolve().parents[2]
BUILD = Path(os.environ.get("DASHBOARD_TEST_BUILD", ROOT / "dashboard" / "dist"))
SHOTS = ROOT / "test-screenshots"
SHOTS.mkdir(exist_ok=True)
LONG_TOOL = "mcp__ai-team-os__ecosystem_deep_review_request_batch"
LONG_TARGET = "repos=acme/payments,acme/search,acme/billing depth=deep queue=nightly"
errors: list[str] = []
reads: list[tuple[float, str]] = []


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if "." not in self.path.rsplit("/", 1)[-1]:
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, *_args):
        pass


@asynccontextmanager
async def isolated_lifespan(_app):
    # No normal startup: no capture, monitor or background services.
    yield


def run(coro):
    return asyncio.run(coro)


def seed(repository, client):
    """Two projects; on Alpha a waiting task, a task whose executor stopped, and a member at work."""
    alpha = run(repository.create_project("Alpha", root_path="/isolated/alpha"))
    beta = run(repository.create_project("Beta", root_path="/isolated/beta"))
    team = run(repository.create_team("alpha-team", "coordinate", project_id=alpha.id))
    stopped = run(repository.create_agent(team.id, "执行者A", "worker"))
    run(repository.update_agent(stopped.id, status=AgentStatus.OFFLINE))
    worker = run(repository.create_agent(team.id, "长工具成员", "worker"))
    # At work: busy, with fresh evidence (Agent Live folds a busy member last heard of long ago).
    run(repository.update_agent(worker.id, status=AgentStatus.BUSY, last_active_at=utc_now()))
    run(repository.create_activity(worker.id, "s-worker", LONG_TOOL, input_summary=LONG_TARGET))

    def write(method, path, payload):
        response = client.request(method, path, json=payload)
        assert response.is_success, response.text
        return response.json().get("data")

    waiting = write("POST", f"/api/projects/{alpha.id}/tasks", {"title": "导出格式待定", "horizon": "short"})
    write("PUT", f"/api/tasks/{waiting['id']}", {
        "waiting_on": {"kind": "user", "target_id": "", "reason": "选哪种导出格式"},
        "expected_revision": waiting["revision"],
    })
    write("POST", f"/api/tasks/{waiting['id']}/memo", {"content": "已写完导出的前半", "author": "执行者A"})
    orphan = write("POST", f"/api/projects/{alpha.id}/tasks", {
        "title": "执行者走了的任务", "horizon": "short", "assigned_to": "执行者A",
    })
    write("PUT", f"/api/tasks/{orphan['id']}", {"status": "running", "expected_revision": orphan["revision"]})
    # An event belongs to the project of its task (the service's own scoping).
    for project, title in ((alpha, "alpha stored"), (beta, "beta stored")):
        task = write("POST", f"/api/projects/{project.id}/tasks", {"title": title, "horizon": "mid"})
        run(repository.create_event("task.created", "api", {"project_id": project.id, "task_id": task["id"],
                                                            "title": title}, entity_id=task["id"], entity_type="task"))
    return alpha, beta


def frame(project_id, title):
    """An event as the service pushes it, and the word that its tables were written."""
    return [
        {"type": "event", "event_type": "task.created", "channel": f"project:{project_id}",
         "data": {"project_id": project_id, "title": title}, "timestamp": utc_now().isoformat()},
        {"type": "changed", "tables": ["tasks", "events"]},
    ]


def activity_checks(page, origin, sockets, alpha, beta):
    """Pushed events stay on their project; a connection back reads the reports again."""
    page.goto(f"{origin}/events?project={alpha.id}")
    page.get_by_text("alpha stored", exact=False).first.wait_for()
    for message in frame(beta.id, "beta pushed"):
        sockets[-1].send(json.dumps(message))
    # The pushed word has the feed read again (its first refresh within a second).
    page.wait_for_timeout(1500)
    feed = page.locator("main").inner_text()
    assert "beta pushed" not in feed, "a push of Beta shows on Alpha's activity"
    assert "beta stored" not in feed and "alpha stored" in feed
    page.screenshot(path=str(SHOTS / "live-activity-scoped.png"))

    # Cut the connection, and let the page connect again (it retries after 3 s; nothing it shows polls sooner).
    connections = len(sockets)
    cut = time.monotonic()
    sockets[-1].close()
    deadline = time.monotonic() + 10
    while len(sockets) == connections and time.monotonic() < deadline:
        page.wait_for_timeout(100)
    assert len(sockets) > connections, "the page did not connect again"
    page.wait_for_timeout(1500)
    again = sorted({path for at, path in reads if at >= cut and path.startswith("/api/analytics/")})
    assert again == ["/api/analytics/agent-productivity", "/api/analytics/timeline", "/api/analytics/tool-usage"], again

    # Every project: the push shows as it comes.
    page.goto(f"{origin}/events")
    page.get_by_text("alpha stored", exact=False).first.wait_for()
    for message in frame(beta.id, "beta pushed everywhere"):
        sockets[-1].send(json.dumps(message))
    page.get_by_text("beta pushed everywhere", exact=False).first.wait_for(timeout=3000)


def tone(page, card, variable):
    """The colour a CSS variable gives inside a card."""
    return card.evaluate(
        "(node, variable) => { const probe = document.createElement('span'); probe.style.color = `var(${variable})`;"
        " node.appendChild(probe); const color = getComputedStyle(probe).color; probe.remove(); return color; }",
        variable,
    )


def task_checks(page, origin, alpha, scheme):
    """The rose wait and the amber stop keep their tone over the card's grey lines."""
    page.goto(f"{origin}/tasks?project={alpha.id}")
    waiting = page.locator(".d-task", has_text="导出格式待定")
    orphan = page.locator(".d-task", has_text="执行者走了的任务")
    waiting.wait_for()
    orphan.wait_for()
    color = lambda locator: locator.evaluate("node => getComputedStyle(node).color")  # noqa: E731
    wait_line = waiting.locator("p.n", has_text="选哪种导出格式")
    progress_line = waiting.locator("p.n", has_text="已写完导出的前半")
    stop_line = orphan.locator("p.n").first
    seen = {"wait": color(wait_line), "stop": color(stop_line), "progress": color(progress_line)}
    expected = {"wait": tone(page, waiting, "--destructive-ink"), "stop": tone(page, orphan, "--warning-ink"),
                "progress": tone(page, waiting, "--muted-foreground")}
    assert seen == expected, (scheme, seen, expected)
    assert len(set(seen.values())) == 3, (scheme, seen)
    waiting.screenshot(path=str(SHOTS / f"live-task-waiting-{scheme}.png"))
    orphan.screenshot(path=str(SHOTS / f"live-task-stopped-{scheme}.png"))


def step_checks(page, origin, alpha, scheme):
    """How long ago stays in the card; the long tool name gives way; the whole step on hover."""
    page.goto(f"{origin}/agent-live?project={alpha.id}")
    card = page.locator(".d-member", has_text="长工具成员")
    step = card.locator("small.d-step")
    step.wait_for()
    box = lambda locator: locator.evaluate(  # noqa: E731
        "node => { const r = node.getBoundingClientRect(); return { left: r.left, right: r.right, width: r.width,"
        " scroll: node.scrollWidth, client: node.clientWidth }; }")
    whole, line = box(card), box(step)
    parts = [box(part) for part in step.locator(":scope > span").all()]
    assert len(parts) == 3, parts
    tool, _target, when = parts
    assert when["right"] <= line["right"] + 0.5 and line["right"] <= whole["right"] + 0.5, (scheme, whole, line, when)
    assert when["scroll"] <= when["client"] + 1, ("how long ago is cut", when)
    assert tool["width"] <= line["width"] / 2 + 0.5, ("the tool name takes more than half the line", tool, line)
    assert step.get_attribute("title") == f"ecosystem_deep_review_request_batch {LONG_TARGET}"
    card.screenshot(path=str(SHOTS / f"live-member-long-tool-{scheme}.png"))


def main():
    with TemporaryDirectory(prefix="aiteam-live-pages-") as temporary:
        repository = StorageRepository(db_url=f"sqlite+aiosqlite:///{temporary}/acceptance.sqlite")
        run(repository.init_db())
        memory = MemoryStore(repository=repository)
        bus = EventBus(repo=repository)
        # Replace the complete production dependency assembly, not only one side.
        deps._repository = repository
        deps._memory_store = memory
        deps._event_bus = bus
        deps._manager = TeamManager(repository=repository, memory=memory)
        deps._task_wall_engine = TaskWallEngine(repo=repository)
        deps._hook_translator = HookTranslator(repo=repository, event_bus=bus)
        app = create_app()
        app.router.lifespan_context = isolated_lifespan
        server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(BUILD)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        # A loopback base URL: the API answers only Hosts that name this machine.
        with TestClient(app, base_url="http://127.0.0.1") as client:
            alpha, beta = seed(repository, client)

            def api(route):
                request = route.request
                url = urlsplit(request.url)
                if not url.path.startswith("/api/"):
                    route.continue_()
                    return
                reads.append((time.monotonic(), url.path))
                if url.path == "/api/settings/language":
                    route.fulfill(json={"mode": "zh", "effective": "zh", "source": "dashboard"})
                elif url.path == "/api/health":
                    route.fulfill(json={"status": "healthy", "version": "isolated",
                                        "contract": CONTRACT_WINDOW.model_dump()})
                elif url.path == "/api/overview":
                    # The side rail reads this machine's sessions: answered as none.
                    route.fulfill(json=Overview(as_of=utc_now(), projects=[]).model_dump(mode="json"))
                elif url.path == "/api/sync/nodes":
                    route.fulfill(json=SyncNodes(role=NodeRole.STANDALONE).model_dump(mode="json"))
                else:
                    body = request.post_data_json if request.post_data else None
                    response = client.request(request.method, url.path + ("?" + url.query if url.query else ""),
                                              json=body)
                    if not response.is_success:
                        errors.append(f"{request.method} {url.path}: {response.status_code}")
                    route.fulfill(status=response.status_code, content_type="application/json",
                                  body=response.content)

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel="chrome")
                try:
                    for scheme in ("light", "dark"):
                        sockets = []
                        context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="zh-CN",
                                                      color_scheme=scheme)
                        context.route_web_socket("**/ws/events", lambda ws, held=sockets: held.append(ws))
                        context.route("**/*", api)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        if scheme == "light":
                            activity_checks(page, origin, sockets, alpha, beta)
                        task_checks(page, origin, alpha, scheme)
                        step_checks(page, origin, alpha, scheme)
                        context.close()
                finally:
                    browser.close()
        server.shutdown()
    assert not errors, errors
    print("live pages: scoped activity, reconnect re-read, task card tones and member step width hold")


if __name__ == "__main__":
    main()
