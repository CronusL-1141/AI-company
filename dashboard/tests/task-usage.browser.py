"""Controlled UI acceptance: only the temporary build and fixture APIs, no shared service.
PYTHONPATH=src /opt/homebrew/bin/python3.12 dashboard/tests/task-usage.browser.py
"""

import functools
import json
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

from aiteam.api.schemas import TaskCompleteBody, TaskCreateBody, TaskUpdateBody
from aiteam.types import Task, TaskWallDigest

ROOT = Path(__file__).resolve().parents[2]
BUILD = Path(os.environ.get("DASHBOARD_TEST_BUILD", ROOT / "dashboard" / "dist"))
OUTPUT = ROOT / "test-screenshots"
OUTPUT.mkdir(exist_ok=True)
NOW = "2026-10-09T09:00:00Z"
PROJECT = "11111111-1111-4111-8111-111111111111"
PARENT = "22222222-2222-4222-8222-222222222222"
CHILD = "33333333-3333-4333-8333-333333333333"
task = dict(
    id=PARENT,
    project_id=PROJECT,
    team_id=None,
    title="发布验收父任务",
    description="保留已有说明",
    status="blocked",
    priority="medium",
    horizon="short",
    tags=[],
    assigned_to="tester",
    result="旧结果",
    parent_id=None,
    depends_on=[CHILD],
    waiting_on={"kind": "user", "target_id": "", "reason": "请确认验收范围"},
    status_note="等待范围确认",
    revision=2,
    created_at=NOW,
    started_at=None,
    completed_at=None,
)
Task.model_validate(task)
child = {**task, "id": CHILD, "title": "未关子任务fixture", "parent_id": PARENT, "waiting_on": None, "depends_on": []}
row = {
    **task,
    "subtasks": [child],
    "subtask_progress": {"completed": 1, "total": 2},
    "latest_progress": {"content": "已完成接口联调", "author": "tester", "timestamp": NOW},
    "waiting_user": True,
    "executor_stopped": True,
    "management_hints": [],
}
item = dict(
    id=PARENT,
    title=task["title"],
    status="blocked",
    priority="medium",
    horizon="short",
    created_at=NOW,
    activity_at=NOW,
    activity_kind="memo",
    activity_memo_type="progress",
    activity_by="tester",
    idle_days=0,
    wall_days=0,
    stale=False,
    blocked_days=0,
    waiting_on=task["waiting_on"],
)
digest = dict(
    project_id=PROJECT,
    as_of=NOW,
    open_total=1,
    by_status={"pending": 0, "running": 0, "blocked": 1, "failed": 0},
    by_horizon={"short": 1, "mid": 0, "long": 0},
    matrix={},
    by_priority={"medium": 1},
    created_7d=1,
    closed_7d=0,
    completed_total=0,
    stale_days=7,
    stale_running=0,
    dormant_days=30,
    dormant_pending=0,
    blocked_oldest_days=0,
    recent=[item],
    top=[],
    heads={},
    stuck=[item],
    text="fixture",
    waiting_user=[item],
)
TaskWallDigest.model_validate(digest)
wall = {
    "wall": {"short": [row], "mid": [], "long": []},
    "digest": digest,
    "stats": {"total": 1, "by_status": {"blocked": 1}, "by_priority": {"medium": 1}, "avg_score": 0},
}
requests = []
errors = []
known_asset_errors = []
state = {"conflict": True, "complete_count": 0, "create_fail": False, "complete_success": False}


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if "." not in self.path.rsplit("/", 1)[-1]:
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, *_args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(BUILD)))
threading.Thread(target=server.serve_forever, daemon=True).start()
origin = f"http://127.0.0.1:{server.server_port}"


def api(route):
    from urllib.parse import urlsplit

    url = urlsplit(route.request.url)
    path = url.path
    if not path.startswith("/api/"):
        route.continue_()
        return
    method = route.request.method
    body = route.request.post_data_json if route.request.post_data else None
    requests.append(dict(path=path, method=method, body=body, query=url.query))

    def send(value, wrapped=False, status=200):
        route.fulfill(status=status, json={"success": True, "data": value, "message": "已保存"} if wrapped else value)

    if path == "/api/settings/language":
        send({"mode": "zh", "effective": "zh", "source": "dashboard"})
    elif path == "/api/health":
        send({"status": "healthy", "version": "fixture"})
    elif path == "/api/projects":
        send(
            [
                {
                    "id": PROJECT,
                    "name": "无团队项目",
                    "root_path": "/fixture",
                    "status": "active",
                    "created_at": NOW,
                    "config": {},
                }
            ],
            True,
        )
    elif path == "/api/teams/dashboard/names":
        send([], True)
    elif path == f"/api/projects/{PROJECT}/task-wall":
        send(wall)
    elif path == f"/api/projects/{PROJECT}/task-wall/digest":
        send(digest)
    elif path == f"/api/projects/{PROJECT}/tasks":
        TaskCreateBody.model_validate(body)
        if state["create_fail"]:
            send({"detail": "创建失败fixture"}, status=400)
        else:
            send({**task, **body}, True)
    elif path == f"/api/tasks/{PARENT}/complete":
        TaskCompleteBody.model_validate(body)
        state["complete_count"] += 1
        if state["complete_success"]:
            assert body["expected_revision"] == 4
            task.update(status="completed", revision=5, completed_at=NOW)
            row["subtask_progress"]["completed"] = 2
            send(task, True)
        else:
            send(
                {
                    "detail": {
                        "message": "父任务尚有未完成子任务",
                        "open_subtasks": [{"id": CHILD, "title": "未关子任务fixture"}],
                    }
                },
                status=409,
            )
    elif path == f"/api/tasks/{PARENT}" and method == "PUT":
        TaskUpdateBody.model_validate(body)
        if state["conflict"]:
            state["conflict"] = False
            send(
                {
                    "detail": {
                        "message": "版本冲突",
                        "current_revision": 3,
                        "current_task": {**task, "revision": 3, "description": "另一人更新的说明"},
                    }
                },
                status=409,
            )
        else:
            assert body["expected_revision"] == 3
            Task.model_validate({**task, **body})
            task.update(body)
            task["revision"] = 4
            send(task, True)
    elif path == f"/api/tasks/{PARENT}":
        send(task, True)
    elif path == f"/api/tasks/{PARENT}/subtasks":
        send({"parent_id": PARENT, "subtasks": row["subtasks"], "total": len(row["subtasks"])}, True)
    elif path == f"/api/tasks/{PARENT}/memo":
        send([], True)
    elif path == "/api/notices/summary":
        send({"notices": 0, "briefings": 0, "tasks": 1, "total": 1, "top": None, "language": "zh"})
    elif path == "/api/notices" or path == "/api/leader-briefings":
        send({"items": [], "total": 0})
    else:
        errors.append("Unexpected API " + path)
        send({"detail": "unexpected fixture endpoint"}, status=500)


metrics = []
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, channel="chrome")
    context = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
    context.route_web_socket("**/ws/events", lambda ws: None)
    context.route("**/*", api)
    context.add_init_script(
        """window.__metrics={lcp:0,cls:0,fid:null};
        new PerformanceObserver(l=>{
          for(const e of l.getEntries())window.__metrics.lcp=e.startTime
        }).observe({type:'largest-contentful-paint',buffered:true});
        new PerformanceObserver(l=>{
          for(const e of l.getEntries())if(!e.hadRecentInput)window.__metrics.cls+=e.value
        }).observe({type:'layout-shift',buffered:true});
        new PerformanceObserver(l=>{
          for(const e of l.getEntries())window.__metrics.fid=e.processingStart-e.startTime
        }).observe({type:'first-input',buffered:true});"""
    )
    page = context.new_page()
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))

    def console(message):
        if message.type != "error" or any(status in message.text for status in ["400", "409", "503"]):
            return
        if message.location.get("url", "").endswith("/vite.svg"):
            known_asset_errors.append(message.text)
        else:
            errors.append(message.text)

    page.on("console", console)
    page.goto(origin + "/tasks")
    page.get_by_role("button", name="创建任务", exact=True).wait_for()
    assert page.get_by_role("button", name="创建任务", exact=True).is_enabled()
    page.get_by_role("button", name="创建任务", exact=True).click()
    page.get_by_label("任务标题", exact=True).fill("项目任务fixture")
    page.get_by_label("父任务", exact=True).select_option(PARENT)
    page.get_by_role("checkbox", name="未关子任务fixture", exact=True).check()
    page.get_by_label("等待对象", exact=True).select_option("user")
    page.get_by_label("等待理由", exact=True).fill("确认范围")
    page.get_by_label("周期", exact=True).select_option("mid")
    page.screenshot(path=str(OUTPUT / "task-create-title-selection.png"), full_page=True)
    state["create_fail"] = True
    page.get_by_role("button", name="提交", exact=True).click()
    page.get_by_role("alert").wait_for()
    assert page.get_by_label("任务标题", exact=True).input_value() == "项目任务fixture"
    state["create_fail"] = False
    page.get_by_role("button", name="提交", exact=True).click()
    page.get_by_role("dialog").wait_for(state="hidden")
    created = next(r for r in requests if r["path"].endswith("/tasks") and r["method"] == "POST")["body"]
    assert created["parent_id"] == PARENT and created["depends_on"] == [CHILD]
    assert "team_id" not in created and created["waiting_on"]["kind"] == "user"
    page.get_by_role("button", name="发布验收父任务", exact=True).focus()
    assert page.get_by_role("button", name="发布验收父任务", exact=True).evaluate("el => el === document.activeElement")
    page.get_by_role("button", name="发布验收父任务", exact=True).press("Enter")
    page.get_by_role("button", name="标记完成", exact=True).click()
    page.get_by_role("alert").get_by_role("button", name="未关子任务fixture", exact=True).wait_for()
    page.screenshot(path=str(OUTPUT / "task-complete-conflict.png"), full_page=True)
    page.get_by_role("button", name="编辑任务", exact=True).click()
    page.get_by_label("任务描述", exact=True).fill("我的输入必须保留")
    page.get_by_role("button", name="清空前置任务", exact=True).click()
    page.get_by_label("父任务", exact=True).select_option("")
    page.get_by_label("当前状态说明", exact=True).fill("")
    page.get_by_label("负责人", exact=True).fill("")
    page.get_by_label("结果", exact=True).fill("")
    page.get_by_label("等待对象", exact=True).select_option("none")
    page.get_by_role("button", name="保存", exact=True).click()
    page.get_by_text("另一人更新的说明", exact=True).wait_for()
    assert page.get_by_label("任务描述", exact=True).input_value() == "我的输入必须保留"
    page.screenshot(path=str(OUTPUT / "task-revision-conflict.png"), full_page=True)
    page.get_by_role("button", name="基于最新版本重试", exact=True).click()
    page.get_by_label("任务描述", exact=True).wait_for(state="hidden")
    updates = [r["body"] for r in requests if r["path"] == f"/api/tasks/{PARENT}" and r["method"] == "PUT"]
    assert len(updates) == 2 and updates[-1]["expected_revision"] == 3
    for body in updates:
        assert body["waiting_on"] is None and body["depends_on"] == [] and "parent_id" not in body
        assert body["status_note"] == "" and body["assigned_to"] is None and body["result"] == ""
        assert "status" not in body, "editing unrelated fields must not convert waiting blockage to manual blockage"
    page.get_by_text("我的输入必须保留", exact=True).wait_for()
    state["complete_success"] = True
    page.get_by_role("button", name="标记完成", exact=True).click()
    page.get_by_role("dialog").get_by_text("已完成", exact=True).wait_for()
    page.screenshot(path=str(OUTPUT / "task-detail-completed.png"), full_page=False)
    assert not page.get_by_role("button", name="标记完成", exact=True).count()
    assert not page.get_by_role("dialog").get_by_text("执行者已停止，任务尚未完成", exact=True).count()
    page.get_by_role("button", name="Close", exact=True).click()
    metrics.append({"width": 1440, "page": "task-core-interactions", **page.evaluate("window.__metrics")})
    for width in [375, 768, 1024, 1440]:
        page.set_viewport_size({"width": width, "height": 1000})
        page.goto(origin + "/tasks")
        page.get_by_role("button", name="创建任务", exact=True).wait_for()
        page.screenshot(path=str(OUTPUT / f"task-wall-{width}.png"), full_page=True)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth && "
            "document.querySelector('main').scrollWidth <= document.querySelector('main').clientWidth"
        ), f"overflow at {width}"
        metrics.append({"width": width, "page": "tasks", **page.evaluate("window.__metrics")})
    page.goto(origin + "/briefings")
    page.get_by_role("heading", name="等用户决定的任务", exact=True).wait_for()
    page.get_by_text("等用户: 请确认验收范围", exact=True).wait_for()
    page.screenshot(path=str(OUTPUT / "briefings-waiting-user.png"), full_page=True)
    assert not errors, errors
    browser.close()
server.shutdown()
(OUTPUT / "task-usage-validation.json").write_text(
    json.dumps(
        {
            "passed": True,
            "metrics": metrics,
            "requests": requests,
            "errors": errors,
            "known_baseline_asset_errors": known_asset_errors,
        },
        ensure_ascii=False,
        indent=2,
    )
)
print(json.dumps({"passed": True, "screenshots": str(OUTPUT), "metrics": metrics}, ensure_ascii=False))
