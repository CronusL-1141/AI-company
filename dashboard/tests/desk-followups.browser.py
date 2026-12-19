"""Controlled UI acceptance of the desk's follow-ups: only a temporary build and fixture APIs, no shared service.

What it walks through, in a real browser:
- a dense rail (nine sessions): robot, project name, what runs and the bar of four on one line, the name kept;
- names cut short in the rail and in a project's pane show in full on hover;
- usage views offer no machine to pick and split by model or project only; no usage request names an origin;
- on an edge, every view keeps its link to the center, usage views included;
- the service goes away and comes back: a project opened meanwhile gets its usage and reports by itself;
- a report saved while its project stays open shows up; a report dated today says today, at 17:20 in Los Angeles.

PYTHONPATH=src python3 dashboard/tests/desk-followups.browser.py
DASHBOARD_TEST_BUILD picks the build (default dashboard/dist); DASHBOARD_ACCEPTANCE_OUTPUT where screenshots go
(default test-screenshots/desk-followups). Every check is reported; the exit status is 1 when any failed.
"""

import functools
import json
import os
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from aiteam.api.routes.reports import ReportMeta
from aiteam.api.schemas import APIListResponse, APIResponse
from aiteam.types import Overview, PricingUsageSeries, TaskWallDigest, UsageImportItem, UsageSeries

ROOT = Path(__file__).resolve().parents[2]
BUILD = Path(os.environ.get("DASHBOARD_TEST_BUILD", ROOT / "dashboard" / "dist"))
SHOTS = Path(os.environ.get("DASHBOARD_ACCEPTANCE_OUTPUT", ROOT / "test-screenshots" / "desk-followups"))
SHOTS.mkdir(parents=True, exist_ok=True)
WIDTH, HEIGHT = 1440, 900


def iso(minutes_from_now: float) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes_from_now)).isoformat()


LONG_TITLE = "Rework the checkout so refunds, partial captures and coupon stacking all settle in one ledger"
PANE_TITLE = ("Move the memory reconcile candidates out of the request path into a worker of its own, "
              "then measure how long the service stalls under a full reconcile")
PROJECTS = [("p-store", "Storefront", [LONG_TITLE]),
            ("p-os", "AI Team OS", [PANE_TITLE, "Release checklist", "Desk follow-ups", "Hook timings", "Docs"]),
            ("p-clinic", "Clinic scheduler", ["Reminders", "Calendar sync", "Waiting list"]),
            ("p-ledger", "Ledger", []), ("p-photos", "Photos", [])]


def overview() -> dict:
    sessions, number = [], 0
    for project_id, _, titles in PROJECTS:
        for title in titles:
            number += 1
            sessions.append(dict(
                session_id=f"s{number}", project_id=project_id, harness="claude-code", title=title,
                started_at=iso(-30 - number), last_active_at=iso(-1), leader_id=f"leader-{number}",
                last_tool="Edit", last_tool_running=True, subagents_running=0, subagents_done=0,
                subagents_working=[], subagents_finished=[]))
    answer = dict(
        as_of=iso(0), sessions=sessions, sessions_complete=True, blocked=[], next=[], done=[],
        projects=[dict(project_id=project_id, name=name, completed_7d=3, running=len(titles), blocked=1, pending=4)
                  for project_id, name, titles in PROJECTS])
    return Overview.model_validate(answer).model_dump(mode="json")


def digest(project_id: str) -> dict:
    return TaskWallDigest.model_validate(dict(
        project_id=project_id, as_of=iso(0), open_total=5, by_status={"running": 1, "blocked": 1, "pending": 3},
        by_horizon={"short": 5}, matrix={}, by_priority={"medium": 5}, created_7d=2, closed_7d=3, completed_total=9,
        stale_days=7, stale_running=0, dormant_days=30, dormant_pending=0, recent=[], top=[], heads={}, stuck=[],
    )).model_dump(mode="json")


# The one group of each split: a model, a project, a machine; unsplit, none.
SPLIT_GROUP = {"model": dict(key="claude-code:claude-model", label="claude-model", harness="claude-code"),
               "project": dict(key="p-os", label="AI Team OS"), "node": dict(key="studio", label="studio")}


def day_series(grain: str, span: int, group_by: str) -> tuple[dict, dict]:
    """A usage series and its amounts: one model, used every third day, or every hour for a day."""
    today = date.today()
    if grain == "day":
        starts = [(today - timedelta(days=span - 1 - n)).isoformat() for n in range(span)]
    else:
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        starts = [(hour - timedelta(hours=span - 1 - n)).isoformat() for n in range(span)]
    group = SPLIT_GROUP.get(group_by)
    key = group["key"] if group else "all"
    used = [n % 3 == 0 for n in range(len(starts))]
    groups = [dict(group, color=1)] if group else []
    buckets = [dict(start=start, state="measured", complete=True, active=on, unmeasured={},
                    values={key: dict(input_tokens=1200, output_tokens=800, cache_creation_tokens=0,
                                      cache_read_tokens=5000, requests=4)} if on and groups else {})
               for start, on in zip(starts, used, strict=True)]
    usage = UsageSeries.model_validate(dict(
        grain=grain, span=span, group_by=group_by, utc_offset_minutes=0, groups=groups, buckets=buckets,
        coverage={"claude-code": dict(measured_from=starts[0][:10], complete_from=starts[0][:10],
                                      backfilled_until=None)},
        recorded_from=starts[0][:10], last_used_at=iso(-5), generated_at=iso(0)))
    amounts = PricingUsageSeries.model_validate(dict(
        buckets=[dict(start=b["start"], unpriced={}, values={
            k: dict(amount_usd="1.25", priced_requests=4, unpriced_requests=0, assumed_tier_requests=0)
            for k in b["values"]}) for b in buckets],
        unpriced=[], unpriced_hosts=[], pending_requests=0, catalog_version=None, first_catalogs=[]))
    return usage.model_dump(mode="json"), amounts.model_dump(mode="json")


IMPORTED = UsageImportItem.model_validate(dict(
    computer_id="away-computer", name="Studio workstation", requests=555, first_bucket=None, last_bucket=None,
    exported_at=iso(-600), imported_at=iso(-590), complete=True, projects=[])).model_dump(mode="json")


def report(report_id: str, project_id: str, title: str, day: str) -> dict:
    return ReportMeta(id=report_id, filename=f"builder_{report_id}_{day}.md", author="builder", topic=report_id,
                      title=title, report_type="analysis", date=day, size_bytes=900, project_id=project_id).model_dump()


TODAY = date.today().isoformat()
CENTER = {"role": "center", "node_id": "studio", "nodes": ["studio", "notebook"], "center_url": ""}
EDGE = {"role": "edge", "node_id": "notebook", "nodes": ["studio", "notebook"], "center_url": "http://center.test:8000/"}
service = {"up": True, "sync": CENTER,
           "reports": {"p-clinic": [report("r-clinic", "p-clinic", "Reminder wording", TODAY)]}}
sockets = []
requests = []
unanswered = set()
results = []


def check(name: str, passed: bool, detail: object = "") -> None:
    results.append((name, passed))
    print(("PASS " if passed else "FAIL ") + name + ("" if passed else f"  -- {detail}"))


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # The browser drops connections it no longer needs (a page left, a context closed): not an error here.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class Static(SimpleHTTPRequestHandler):
    def do_GET(self):
        if "." not in self.path.rsplit("/", 1)[-1]:
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, *_args):
        pass


def api(route):
    url = urlsplit(route.request.url)
    path, query = url.path, parse_qs(url.query)
    if not service["up"]:
        route.abort("connectionrefused")
        return
    requests.append(f"{path}?{url.query}")

    def send(value, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(value))

    one = lambda name: query.get(name, [""])[0]  # noqa: E731
    if path == "/api/health":
        send({"status": "healthy", "version": "fixture", "contract": {"current": 99}})
    elif path == "/api/settings/language":
        send({"mode": "zh", "effective": "zh", "source": "dashboard"})
    elif path == "/api/overview":
        send(overview())
    elif path == "/api/sync/nodes":
        send(service["sync"])
    elif path == "/api/notices/summary":
        send(dict(notices=0, briefings=0, tasks=0, total=0, top_count=0, others=0, top=None, language="zh"))
    elif path.endswith("/task-wall") and path.startswith("/api/projects/"):
        send({"wall": {}, "digest": digest(path.split("/")[3])})
    elif path == "/api/reports":
        send(service["reports"].get(one("project_id"), []))
    elif path == "/api/workflows":
        send(APIListResponse(data=[], total=0).model_dump())
    elif path == "/api/usage/imports":
        send(APIListResponse[UsageImportItem](data=[IMPORTED], total=1).model_dump(mode="json"))
    elif path in ("/api/usage/series", "/api/pricing/usage-series"):
        usage, amounts = day_series(one("grain"), int(one("span")), one("group_by"))
        send(APIResponse(data=usage if path == "/api/usage/series" else amounts).model_dump(mode="json"))
    elif path == "/api/projects":
        projects = [dict(id=p, name=n, status="active") for p, n, _ in PROJECTS]
        send(APIListResponse(data=projects, total=len(projects)).model_dump())
    else:
        unanswered.add(path)
        send({"detail": "not in this fixture"}, status=404)


def socket(ws):
    # Away: the handshake goes to the static server, which is no WebSocket, and fails as a refused one would.
    if not service["up"]:
        ws.connect_to_server()
        return
    sockets.append(ws)


def go_away():
    service["up"] = False
    for ws in sockets:
        ws.close()
    sockets.clear()


def tell(tables):
    for ws in sockets:
        ws.send(json.dumps({"type": "changed", "channel": "tables", "tables": tables}))


def open_page(browser, origin, *, scheme="light", timezone=None):
    context = browser.new_context(viewport={"width": WIDTH, "height": HEIGHT}, color_scheme=scheme,
                                  timezone_id=timezone, locale="zh-CN")
    page = context.new_page()
    page.route("**/api/**", api)
    page.route_web_socket("**/ws/events", socket)
    return context, page


RAIL_ROWS = """() => [...document.querySelectorAll('.d-runs a.d-run')].map((row) => {
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return { top: r.top, bottom: r.bottom, left: r.left, width: r.width, mid: (r.top + r.bottom) / 2 };
  };
  const name = row.querySelector('strong');
  return { name: name.textContent, whole: name.scrollWidth <= name.clientWidth + 1, row: box(row),
    nameBox: box(name), what: box(row.querySelector('small')), bar: box(row.querySelector('.d-pcs')),
    bot: box(row.querySelector('.d-bot')) };
})"""
MACHINE_PICKER = 'header.d-top [aria-label="来源机器"]'
CENTER_LINK = 'header.d-top a:text-is("全量视图在中心")'
SPLITS = '[role="group"][aria-label="拆分方式"] button'
RECENT_REPORTS = '.d-block:has(h3:text-is("最近报告"))'


def appears(label: str, *waits) -> None:
    """Passes when each wait, in turn, sees what it waits for."""
    try:
        for wait in waits:
            wait()
        check(label, True)
    except Exception as error:  # noqa: BLE001 - what did not show up is the failure reported
        check(label, False, error)


def rail_checks(page, label):
    page.wait_for_selector(".d-runs.dense a.d-run")
    rows = page.evaluate(RAIL_ROWS)
    check(f"{label}: three projects at work, dense", len(rows) == 3, rows)
    for row in rows:
        box, bar = row["row"], row["bar"]
        one_line = (bar["top"] >= box["top"] - 1 and bar["bottom"] <= box["bottom"] + 1
                    and abs(bar["mid"] - row["bot"]["mid"]) < 6 and bar["left"] > row["what"]["left"]
                    and box["bottom"] - box["top"] <= 40)
        check(f"{label}: {row['name']}: robot, name, what runs and bar on one line", one_line, row)
        whole = row["whole"] and row["nameBox"]["width"] > 20
        check(f"{label}: {row['name']}: the project name is shown whole", whole, row)


def tip_for(page, selector, expected, label):
    page.mouse.move(0, 0)
    page.hover(selector)
    tip = page.locator(".d-tip")
    appears(label, lambda: tip.wait_for(timeout=2000))
    if tip.count():
        check(f"{label}: in full", tip.inner_text() == expected, tip.inner_text())


def rail_and_tips(browser, origin):
    """The rail with nine sessions, in light and dark; the names cut short in it and in the pane."""
    for scheme in ("light", "dark"):
        context, page = open_page(browser, origin, scheme=scheme)
        page.goto(f"{origin}/?project=p-os")
        rail_checks(page, scheme)
        page.wait_for_selector(".d-pane .d-sess")
        page.screenshot(path=str(SHOTS / f"rail-9-sessions-{scheme}.png"))
        if scheme == "light":
            store = 'a.d-run:has(strong:text-is("Storefront")) small'
            tip_for(page, store, page.locator(store).inner_text(), "rail: a session line cut short shows on hover")
            tip_for(page, f'.d-pane .d-sess strong:text-is("{PANE_TITLE}")', PANE_TITLE,
                    "pane: a session name cut short shows on hover")
            page.mouse.move(0, 0)
            # The picker loads lazily, once the nodes are read.
            appears("overview: the header offers the machine of the sessions",
                    lambda: page.locator(MACHINE_PICKER).wait_for(timeout=5000))
        context.close()


def usage_without_machine(browser, origin):
    """Usage views: nothing to pick; whatever was picked before, no usage request names an origin."""
    context, page = open_page(browser, origin)
    page.goto(f"{origin}/usage/overview")
    page.wait_for_selector(".d-usage")
    page.wait_for_load_state("networkidle")
    picker = page.locator(MACHINE_PICKER)
    check("usage page: the header offers no machine", picker.count() == 0)
    splits = page.locator(SPLITS).all_inner_texts()
    check("usage page: splits by model and by project only, though machines sync and one was imported",
          splits == ["按模型", "按项目"], splits)
    if picker.count():
        # What an older page allowed: an imported computer picked there, carried back to the project pane.
        picker.click()
        page.get_by_role("option", name="Studio workstation").click()
        page.wait_for_load_state("networkidle")
    page.screenshot(path=str(SHOTS / "usage-page-no-machine.png"))
    page.goto(f"{origin}/?project=p-os")
    page.wait_for_selector(".d-pusage .d-phead")
    page.wait_for_load_state("networkidle")
    usage = [r for r in requests if r.startswith(("/api/usage/series", "/api/pricing/usage-series"))]
    named = [r for r in usage if "origin=" in r]
    check("usage requests name no origin", bool(usage) and not named, named)
    context.close()


def edge_keeps_center(browser, origin):
    """On an edge, the link to the center stays on every view; usage views still offer no machine."""
    service["sync"] = EDGE
    context, page = open_page(browser, origin)
    try:
        for path, offers in (("/usage/overview", False), ("/projects/p-os?tab=usage", False), ("/", True)):
            page.goto(f"{origin}{path}")
            appears(f"edge {path}: the header links to the center",
                    lambda: page.locator(CENTER_LINK).wait_for(timeout=5000))
            page.wait_for_load_state("networkidle")
            if offers:
                appears(f"edge {path}: the header offers the machine",
                        lambda: page.locator(MACHINE_PICKER).wait_for(timeout=5000))
            else:
                check(f"edge {path}: the header offers no machine", page.locator(MACHINE_PICKER).count() == 0)
            if path == "/usage/overview":
                page.screenshot(path=str(SHOTS / "edge-usage-center-link.png"))
    finally:
        service["sync"] = CENTER
        context.close()


def away_and_back(browser, origin):
    """The service goes away; a project opened meanwhile fills in by itself once it is back, and keeps up."""
    context, page = open_page(browser, origin)
    page.goto(f"{origin}/?project=p-os")
    page.wait_for_selector(".d-pusage .d-phead")
    go_away()
    page.wait_for_selector(".d-trouble", timeout=15000)
    page.click('a.d-run:has(strong:text-is("Clinic scheduler"))')
    usage_failed = page.locator('.d-pusage [role="alert"]')
    usage_failed.wait_for(timeout=15000)
    reports = page.locator(RECENT_REPORTS)
    check("away: the reports not read say so, with the way to all of them",
          reports.locator('[role="alert"]').count() == 1 and reports.locator('a.to').count() == 1)
    page.screenshot(path=str(SHOTS / "service-away.png"))

    service["up"] = True
    appears("back: the project's usage comes by itself",
            lambda: usage_failed.wait_for(state="detached", timeout=20000),
            lambda: page.wait_for_selector(".d-pusage dd.num", timeout=5000))
    appears("back: the project's reports come by themselves",
            lambda: reports.locator('a.d-fi:has-text("Reminder wording")').wait_for(timeout=10000))
    check("back: still on the same project", "project=p-clinic" in page.url, page.url)
    page.screenshot(path=str(SHOTS / "service-back.png"))

    service["reports"]["p-clinic"].insert(0, report("r-new", "p-clinic", "Fresh findings", TODAY))
    tell(["reports"])
    appears("a report saved while the pane is open shows up",
            lambda: reports.locator('a.d-fi:has-text("Fresh findings")').wait_for(timeout=10000))
    context.close()


def report_of_today(browser, origin):
    """A report of today, read at 17:20 in Los Angeles (already the next day in UTC)."""
    service["reports"]["p-clinic"] = [report("r-la", "p-clinic", "Written this afternoon", "2026-12-18")]
    context, page = open_page(browser, origin, timezone="America/Los_Angeles")
    page.clock.set_fixed_time(datetime.fromisoformat("2026-12-18T17:20:00-08:00"))
    page.goto(f"{origin}/?project=p-clinic")
    when = page.locator(f'{RECENT_REPORTS} a.d-fi:has-text("Written this afternoon") time')
    when.wait_for(timeout=10000)
    check("a report dated today says today at 17:20 in Los Angeles", when.inner_text() == "今天", when.inner_text())
    context.close()


def main() -> int:
    server = Server(("127.0.0.1", 0), functools.partial(Static, directory=str(BUILD)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            origin = f"http://127.0.0.1:{server.server_port}"
            try:
                for scenario in (rail_and_tips, usage_without_machine, edge_keeps_center, away_and_back,
                                 report_of_today):
                    scenario(browser, origin)
            finally:
                browser.close()
    finally:
        server.shutdown()
    if unanswered:
        print("not in this fixture:", sorted(unanswered))
    failed = [name for name, passed in results if not passed]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
