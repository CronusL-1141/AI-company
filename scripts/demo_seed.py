"""Seed a neutral demo AI Team OS database for screenshots and walkthroughs.

Builds a self-contained SQLite database at the ``--db`` path using the project's
own storage layer (``types`` Pydantic models + ``storage.models`` ORM +
``storage.connection`` async session). Everything written is generic, English and
technology-neutral (a fictional "Aurora Web Platform" product and three projects
beside it), so the dashboard can be demoed without exposing any real project vocabulary.

What it creates (all DB-backed, portable):
  * 4 projects             "Aurora Web Platform" (the newest, so pages open on it),
                           a mobile app with a Codex session at work, and an analytics
                           pipeline and a docs portal with none
  * 2 delivery teams       Platform Core + Quality Guild (active, Claude Code)
  * 1 Codex session team   Codex Leader + members with Codex-style nicknames
  * 3 more project teams   one each beside Aurora, plus the mobile app's Codex session
  * 4 workflow teams        1 completed-rich + 1 running-inflight + 2 light completed
  * 1 session container     completed CC-session team (history)
  * 1 archived team         plain delivery squad (history)
  * 4 sessions at work     two Claude Code and two Codex, opened hours ago, each with
                           the title its host gives it (LIVE_SESSIONS)
  * 3 leader agents         two Claude sessions (context watermarks) + one Codex
  * 7 worker agents         varied status / trust score / model (some ctx bars)
  * 5 workflow members      members of the running workflow team
  * 21 tasks               every status and horizon; recent work, a stale running
                           task, a blocked and a failed one, dormant backlog
  * 32 more tasks          done, running, held and waiting in each other project
  * ~40 task memos         mixed authors and types, several in the last hours
  * 4 briefings            three decisions waiting on the user, one resolved
  * 8 user notices         four queued (one snoozed; terminal deliveries) + four
                           recent blocks, written through the notice ledger itself
  * a year of usage        ~240 finished sessions (container team + offline leader
                           each) spread over the projects as they were worked on,
                           in the usage ledger: Claude Code by the ledger's writer,
                           Codex from session logs by the API's own recorder
  * 1 Codex plan account   three days of quota observations (5-hour and weekly
                           windows), drawn from the Codex sessions' requests
  * 2 reports              a design doc and an analysis
  * 1 meeting + 6 messages sprint planning, two discussion rounds
  * ~130 agent activities  spread across the last ~20h (fills swimlane / analytics)
  * 80+ events             spread across the last six weeks
  * 4 workflow runs        with per-agent telemetry (swimlanes, one failed lane)
  * token usage            measured on most dispatches, agent->task edges from
                           memo authorship (the usage_attribution tool)
  * 18 ecosystem profiles  real public open-source repos, neutral metadata

Live state decays: the API resets busy agents on startup and its reaper takes a
busy hook agent offline after five quiet minutes. Run with ``--refresh-live``
against an existing demo database (API running) to put the working agents,
the running workflow and the fixture transcripts back to "a minute ago", and to
open the sessions at work again as many minutes ago as LIVE_SESSIONS says.

The Codex sessions' logs and the state database their titles are read from are
written to ``aurora-codex-home`` next to the project root: start the demo API with
``CODEX_HOME`` set to that folder to see the Codex titles and the plan's dollar amounts.

Two of the project-detail cards are LIVE probes, NOT rows in the DB (探查结论):
  * Leaders (with context %) and the Claude Code session titles come from
    ``session_probe`` reading ``<Claude config>/projects/<slug>/*.jsonl``
    transcripts, keyed on project.root_path.
  * Worktrees come from ``worktree_probe`` running ``git worktree list`` on
    project.root_path.
Pass ``--fixture`` to also build a throwaway git repo (with two worktrees) and
two synthetic session transcripts under the project's root_path, so those two
cards render for a project-detail screenshot. Without ``--fixture`` the DB is a
clean, portable artifact and those two cards degrade gracefully to empty.

Everything it writes stays in the demo sandbox, the folder of ``--db``: the
database, the project root and the worktrees beside it, the demo Codex home, and
with ``--fixture`` the transcripts in the Claude Code config folder (so point
``CLAUDE_CONFIG_DIR`` into the sandbox). Before writing anything it checks where
these resolve, and refuses to run when one is outside the sandbox, when the
sandbox holds the account's home folder, or when ``--db`` is the OS database in
effect (even with ``--force``). The fixture's git runs apart from the account's git:
no system or global configuration, no inherited ``GIT_*`` variable, no hooks, and
a neutral demo identity. Running ``--force --fixture`` again in the same folder
builds the fixture anew; a fixture that cannot be built exits with an error.

Usage:
    mkdir -p /tmp/aiteam-demo
    python3 scripts/demo_seed.py --db /tmp/aiteam-demo/demo.db [--force]
    CLAUDE_CONFIG_DIR=/tmp/aiteam-demo/claude \\
        python3 scripts/demo_seed.py --db /tmp/aiteam-demo/demo.db --force --fixture
    CLAUDE_CONFIG_DIR=/tmp/aiteam-demo/claude \\
        python3 scripts/demo_seed.py --db /tmp/aiteam-demo/demo.db --refresh-live

Options:
    --db PATH        Target SQLite file to build (required).
    --force          Overwrite the target file if it already exists.
    --fixture        Also build the git + transcript fixture for the live-probe
                     project-detail cards (leaders / worktrees). Machine-local.
    --refresh-live   Do not build: refresh the live state of an existing demo DB.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import math
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import func, select

# src layout: make ``import aiteam`` resolve to THIS checkout, not any globally
# installed copy - the seed must exercise the local storage layer under test.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aiteam.api import session_probe  # noqa: E402
from aiteam.clock import from_timestamp, utc_now  # noqa: E402
from aiteam.database_path import default_db_path, same_database  # noqa: E402
from aiteam.paths import DB_NAME, DataDirMissing, codex_state_db_path, os_data_dir  # noqa: E402
from aiteam.services.claude_tariff import TariffHistory  # noqa: E402
from aiteam.services.codex_usage_recorder import CodexUsageRecorder  # noqa: E402
from aiteam.services.notices import ledger  # noqa: E402
from aiteam.services.pricing import load_catalog, quote_requests  # noqa: E402
from aiteam.services.usage_buckets import as_claude_buckets  # noqa: E402
from aiteam.storage.account_monitor import MonitorRepository  # noqa: E402
from aiteam.storage.account_usage import AccountUsageRepository  # noqa: E402
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository  # noqa: E402
from aiteam.storage.connection import close_db, get_session, init_db  # noqa: E402
from aiteam.storage.models import (  # noqa: E402
    AgentActivityModel,
    AgentModel,
    EcosystemRepoProfileModel,
    EventModel,
    KnowledgeLinkModel,
    LeaderBriefingModel,
    MeetingMessageModel,
    MeetingModel,
    ProjectModel,
    ReportModel,
    TaskMemoModel,
    TaskModel,
    TeamModel,
    UsageTimeBucketModel,
    WorkflowAgentModel,
    WorkflowRunModel,
)
from aiteam.storage.repository import StorageRepository  # noqa: E402
from aiteam.storage.usage_buckets import UsageBucketStore  # noqa: E402
from aiteam.types import (  # noqa: E402
    AGENT_TASK_LINK_FROM_KIND,
    AGENT_TASK_LINK_SOURCE,
    AGENT_TASK_LINK_TO_KIND,
    AGENT_TASK_LINK_TYPE,
    Agent,
    AgentActivity,
    AgentStatus,
    EcosystemRepoProfile,
    Event,
    EventType,
    HarnessId,
    LeaderBriefing,
    Meeting,
    MeetingMessage,
    MeetingStatus,
    NoticeDelivery,
    NoticeStatus,
    OrchestrationMode,
    PlanUsageSnapshot,
    PricingAccount,
    PricingQuotaSnapshot,
    PricingQuoteRequest,
    PricingRequestLine,
    Project,
    Report,
    Task,
    TaskHorizon,
    TaskMemo,
    TaskPriority,
    TaskStatus,
    Team,
    TeamStatus,
    TokenSource,
    WorkflowAgent,
    WorkflowRun,
)
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, PricedBucketRow, bucket_of  # noqa: E402

# Anchor every timestamp to a single "now" so relative offsets stay coherent.
NOW = utc_now()

# The demo's projects. Aurora is the newest, so the overview opens on it.
AURORA = "Aurora Web Platform"
MOBILE = "Mobile Companion App"
PIPELINE = "Analytics Pipeline"
DOCS = "Developer Docs Portal"

# Models the bundled price lists carry, so that the demo's usage has amounts. A demo is
# offline and prices at the bundled catalog: the Codex models are ones its latest release
# verified, so the plan page asks for no price review.
CLAUDE_MAIN, CLAUDE_HELPER, CLAUDE_LIGHT = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
CODEX_MAIN, CODEX_CODE = "gpt-6.3-astra", "gpt-6.2-sol"

# Workflow run identifiers (neutral, Aurora-themed).
WF_SDKGEN = "wf_aurora_sdkgen_01"       # completed + rich telemetry (view ②)
WF_METRICS = "wf_aurora_metrics_07"     # running + in-flight agents
WF_FIXTURES = "wf_aurora_fixtures_04"   # light completed (history)
WF_APIDIFF = "wf_aurora_apidiff_05"     # light completed (history)

# Demo CC session ids for the two Claude leaders (fixture transcripts reuse these).
LEADER_SESSIONS = {
    "atlas-lead": "a1c0ffee-0001-4d00-9000-aurora000001",
    "nova-qa": "b2d0face0-0002-4d00-9000-aurora000002",
}
# Context token totals → watermark percentages (÷ 1,000,000 window).
LEADER_CTX_TOKENS = {
    "atlas-lead": 421_000,   # ~42.1%
    "nova-qa": 184_000,      # ~18.4%
}
# The Codex session: its root thread id names the session team and the leader.
CODEX_ROOT = "0199f3a2-6c1d-7b40-8e21-5a9d0c3e7f41"
# Codex members keep their native nicknames; role is a separate field.
CODEX_MEMBERS = (("Hypatia", "explorer"), ("Kepler", "worker"), ("Noether", "worker"))
# The Codex session at work in the mobile project, and its members.
MOBILE_ROOT = "0199f3b8-2e4a-7c10-9d35-6b1e2f4a8c07"
MOBILE_MEMBERS = (("Euclid", "explorer"), ("Galileo", "worker"))


class LiveSession(NamedTuple):
    """A session at work now: where, its leader, the title its host gives it, and since when."""

    project: str
    leader: str
    harness: HarnessId
    title: str
    opened_minutes: float


# Session id -> the session. The title goes where the host keeps it (the transcript's
# ai-title line, the Codex state database); --refresh-live opens them again this long ago.
LIVE_SESSIONS: dict[str, LiveSession] = {
    LEADER_SESSIONS["atlas-lead"]: LiveSession(
        AURORA, "atlas-lead", HarnessId.CLAUDE_CODE, "Plan the authentication milestone", 205),
    LEADER_SESSIONS["nova-qa"]: LiveSession(
        AURORA, "nova-qa", HarnessId.CLAUDE_CODE, "Review the checkout test plan", 110),
    CODEX_ROOT: LiveSession(AURORA, "Codex Leader", HarnessId.CODEX, "Harden public API error responses", 370),
    MOBILE_ROOT: LiveSession(MOBILE, "Codex Leader", HarnessId.CODEX, "Add offline mode to the order list", 65),
}

# What "working right now" looks like: (session, name) -> (status, minutes since last
# activity, current task). A name is one agent within its session only: every Codex
# session's leader is "Codex Leader". Applied at build time and again by --refresh-live,
# because the API resets busy agents when it starts and the reaper offlines quiet busy
# hook agents.
_ATLAS, _NOVA = LEADER_SESSIONS["atlas-lead"], LEADER_SESSIONS["nova-qa"]
LIVE_STATE: dict[tuple[str, str], tuple[AgentStatus, float, str | None]] = {
    (_ATLAS, "atlas-lead"): (AgentStatus.BUSY, 1, "Coordinating the authentication milestone"),
    (_NOVA, "nova-qa"): (AgentStatus.BUSY, 3, "Reviewing the checkout test plan"),
    (CODEX_ROOT, "Codex Leader"): (AgentStatus.BUSY, 1, "Hardening public API error responses"),
    (_ATLAS, "orion-backend"): (AgentStatus.BUSY, 2, "Adding rate limiting to the public API"),
    (_ATLAS, "corvus-backend"): (AgentStatus.WAITING, 40, "Draining the notification queue backlog"),
    (_ATLAS, "vega-frontend"): (AgentStatus.WAITING, 55, None),
    (_NOVA, "sirius-reviewer"): (AgentStatus.BUSY, 4, "Reviewing the notification service refactor"),
    (_NOVA, "mira-qa-eng"): (AgentStatus.BUSY, 3, "Drafting the API outage runbook"),
    (CODEX_ROOT, "Hypatia"): (AgentStatus.BUSY, 1, "Mapping error responses across public routes"),
    (CODEX_ROOT, "Kepler"): (AgentStatus.BUSY, 2, "Adding problem+json error bodies"),
    (CODEX_ROOT, "Noether"): (AgentStatus.WAITING, 12, None),
    (MOBILE_ROOT, "Codex Leader"): (AgentStatus.BUSY, 1, "Adding offline mode to the order list"),
    (MOBILE_ROOT, "Galileo"): (AgentStatus.BUSY, 2, "Caching orders for offline reads"),
    (MOBILE_ROOT, "Euclid"): (AgentStatus.WAITING, 25, None),
}

# Codex plan account: the capacities the simulated quota percentages are drawn
# from (USD at standard API rates). The page estimates them back from the saved
# observations, so the two numbers it shows land near these.
PLAN_CAPACITY_WEEK_USD = Decimal("900")
PLAN_CAPACITY_5H_USD = Decimal("140")
PLAN_WEEK_MS = 604_800_000
PLAN_5H_MS = 18_000_000


def ago(days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
    """Return a timestamp *days/hours/minutes* before :data:`NOW`."""
    return NOW - timedelta(days=days, hours=hours, minutes=minutes)


def _cc_id(run: str, index: int) -> str:
    """A stable hex agent id shaped like the ones Claude Code assigns."""
    return "a" + hashlib.sha1(f"{run}:{index}".encode()).hexdigest()[:16]


def _uuid(label: str) -> str:
    """A stable UUID for a demo row, so reruns produce the same ids."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"aurora-demo:{label}"))


def _delta_days(ts: datetime) -> float:
    """Fractional days between *ts* and NOW (for event `ago(...)` offsets)."""
    return (NOW - ts).total_seconds() / 86400.0


def _opened(session_id: str) -> datetime:
    """When a session at work now opened."""
    return ago(minutes=LIVE_SESSIONS[session_id].opened_minutes)


def _apply_live_state(agents: Iterable[Agent]) -> None:
    """Put the agents of LIVE_STATE in their working state (the same table --refresh-live applies)."""
    for agent in agents:
        if (state := LIVE_STATE.get((agent.session_id or "", agent.name))) is not None:
            agent.status, minutes, agent.current_task = state
            agent.last_active_at = ago(minutes=minutes)


class TaskWall:
    """Tasks, their memos and their status changes, from task specs of one or more projects.

    A spec is ``(title, team, assignee, status, priority, horizon, created, started, moved,
    result, depends_on, memos)``: day offsets before NOW, ``moved`` being when the task
    reached its current status (blocked / failed / completed), and each memo
    ``(author, memo_type, content, hours_ago)``. Titles are unique across the demo.
    """

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self.memos: list[TaskMemo] = []
        # (task, status it moved to, when): replayed as task.updated events.
        self.status_changes: list[tuple[Task, TaskStatus, datetime]] = []

    def add(self, pid: str, specs: list[tuple], descriptions: dict[str, str], *,
            tags: Callable[[Team], list[str]]) -> None:
        for (title, team, assignee, status, prio, horizon, cdays, sdays, mdays,
             result, deps, memo_list) in specs:
            moved_at = ago(days=mdays) if mdays is not None else None
            task = Task(
                id=_uuid(f"task:{title}"),
                team_id=team.id,
                title=title,
                description=descriptions.get(title, ""),
                status=status,
                assigned_to=assignee,
                result=result,
                project_id=pid,
                priority=prio,
                horizon=horizon,
                depends_on=[_uuid(f"task:{d}") for d in deps],
                tags=tags(team),
                created_at=ago(days=cdays),
                started_at=ago(days=sdays) if sdays is not None else None,
                completed_at=moved_at if status is TaskStatus.COMPLETED else None,
            )
            self.tasks[title] = task
            if task.started_at is not None:
                self.status_changes.append((task, TaskStatus.RUNNING, task.started_at))
            if moved_at is not None:
                self.status_changes.append((task, status, moved_at))
            for author, memo_type, content, hours in memo_list:
                self.memos.append(TaskMemo(
                    task_id=task.id,
                    project_id=pid,
                    author=author,
                    memo_type=memo_type,
                    content=content,
                    scope_path="/project/platform",
                    created_at=ago(hours=hours),
                ))


def _codex_session(
    project_id: str, root: str, summary: str, members: tuple[tuple[str, str], ...],
) -> tuple[Team, dict[str, Agent]]:
    """A Codex session at work as the adapter registers it: the team named after the root thread,
    its "Codex Leader" and its members (native nickname, role beside it). Their working state is
    LIVE_STATE's (_apply_live_state)."""
    team = Team(name=f"session-{root}", mode=OrchestrationMode.COORDINATE, project_id=project_id,
                status=TeamStatus.ACTIVE, summary=summary, config={"kind": "session", "owner_session_id": root},
                created_at=_opened(root), updated_at=ago(minutes=1))

    def agent(name: str, role: str, tool_use_id: str, created: datetime, trust: float) -> Agent:
        return Agent(team_id=team.id, name=name, role=role, status=AgentStatus.WAITING, trust_score=trust,
                     model=CODEX_MAIN, project_id=project_id, source="hook", harness=HarnessId.CODEX,
                     session_id=root, cc_tool_use_id=tool_use_id, created_at=created,
                     last_active_at=ago(minutes=30))

    crew = {"Codex Leader": agent("Codex Leader", "leader", root, _opened(root), 0.8)}
    for index, (name, role) in enumerate(members):
        crew[name] = agent(name, role, _uuid(f"codex-member:{root}:{index}"),
                           _opened(root) + timedelta(minutes=8 + index * 10), 0.6)
    team.leader_agent_id = crew["Codex Leader"].id
    return team, crew


class SideProjects(NamedTuple):
    """The projects beside Aurora, with what the overview's rail and figures draw from."""

    projects: list[Project]
    teams: list[Team]
    agents: list[Agent]


def _side_projects(parent: Path, wall: TaskWall) -> SideProjects:
    """Three more projects, each with done, running, held and waiting tasks in its own mix.

    The mobile app has a Codex session at work; the pipeline and the docs portal have none
    (they last worked two and nine days ago, see USAGE_PATTERNS).
    """
    # name -> (folder, description, created days ago, team, team summary, task specs as TaskWall.add)
    plans = {
        MOBILE: ("mobile-app-src", "iOS and Android companion app: orders, sign-in and notifications.", 222,
                 "Mobile Squad", "Builds and ships the companion app.", lambda t: [
            ("Add biometric sign-in", t, "Galileo", TaskStatus.COMPLETED, TaskPriority.HIGH,
             TaskHorizon.SHORT, 9, 7, 2,
             "Face and fingerprint sign-in, with the passcode as fallback.", [],
             [("Galileo", "summary", "Biometric sign-in works on both platforms.", 2 * 24 + 1)]),
            ("Fix push notification deep links", t, "Euclid", TaskStatus.COMPLETED, TaskPriority.HIGH,
             TaskHorizon.SHORT, 6, 5, 3,
             "Notifications open the screen they are about.", [], []),
            ("Cache product images on device", t, "Galileo", TaskStatus.COMPLETED, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 8, 6, 4,
             "Images load from the device cache after the first view.", [], []),
            ("Ship dark mode for settings", t, "Euclid", TaskStatus.COMPLETED, TaskPriority.LOW,
             TaskHorizon.SHORT, 7, 6, 5.5,
             "Settings follow the system appearance.", [], []),
            ("Set up mobile CI builds", t, "Galileo", TaskStatus.COMPLETED, TaskPriority.HIGH,
             TaskHorizon.MID, 30, 28, 20,
             "Every merge builds signed test apps for both stores.", [], []),
            ("Add offline mode to the order list", t, "Galileo", TaskStatus.RUNNING, TaskPriority.HIGH,
             TaskHorizon.SHORT, 3, 1, None, None, [],
             [("Galileo", "progress", "Orders load from the local cache; sync conflicts next.", 0.3)]),
            ("Reduce cold start time", t, "Euclid", TaskStatus.RUNNING, TaskPriority.MEDIUM,
             TaskHorizon.MID, 10, 4, None, None, [],
             [("Euclid", "progress", "Deferred analytics setup; cold start down from 2.8s to 2.1s.", 26)]),
            ("Publish the Android beta", t, "Galileo", TaskStatus.BLOCKED, TaskPriority.HIGH,
             TaskHorizon.SHORT, 6, 5, 3, None, ["Reduce cold start time"],
             [("Codex Leader", "decision", "Hold the beta until cold start is under two seconds.", 3 * 24)]),
            ("Support tablet layouts", t, "Euclid", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.MID, 12, None, None, None, [], []),
            ("Localize the checkout flow", t, "Galileo", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.MID, 9, None, None, None, [], []),
            ("Add an in-app feedback form", t, "Euclid", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 20, None, None, None, [], []),
            ("Migrate the analytics SDK", t, "Galileo", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 33, None, None, None, [], []),
        ]),
        PIPELINE: ("analytics-pipeline-src", "Event ingestion, nightly loads and the metrics warehouse.", 332,
                   "Data Platform", "Owns ingestion and the warehouse.", lambda t: [
            ("Backfill March order events", t, "quasar-data", TaskStatus.COMPLETED, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 6, 4, 2,
             "Backfilled 41M events; counts match the source.", [], []),
            ("Partition the events table by day", t, "quasar-data", TaskStatus.COMPLETED, TaskPriority.HIGH,
             TaskHorizon.MID, 60, 55, 40,
             "Queries scan one day instead of the whole table.", [], []),
            ("Move nightly jobs to incremental loads", t, "pulsar-etl", TaskStatus.RUNNING, TaskPriority.HIGH,
             TaskHorizon.MID, 14, 9, None, None, [],
             [("pulsar-etl", "progress", "Orders and sessions load incrementally; payments next.", 2 * 24)]),
            ("Rotate warehouse credentials", t, "quasar-data", TaskStatus.BLOCKED, TaskPriority.HIGH,
             TaskHorizon.SHORT, 8, 6, 5, None, [],
             [("quasar-data", "issue", "Waiting on the new service account from security.", 5 * 24)]),
            ("Add EU data residency", t, "pulsar-etl", TaskStatus.BLOCKED, TaskPriority.MEDIUM,
             TaskHorizon.LONG, 25, 20, 12, None,
             ["Rotate warehouse credentials"], []),
            ("Deduplicate session events", t, "pulsar-etl", TaskStatus.PENDING, TaskPriority.HIGH,
             TaskHorizon.SHORT, 5, None, None, None, [], []),
            ("Alert on late batches", t, "quasar-data", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 7, None, None, None, [], []),
            ("Build the churn dashboard", t, "quasar-data", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.MID, 11, None, None, None, [], []),
            ("Document the metrics catalog", t, "pulsar-etl", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 30, None, None, None, [], []),
            ("Archive raw logs after 90 days", t, "pulsar-etl", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 45, None, None, None, [], []),
        ]),
        DOCS: ("docs-portal-src", "Public developer documentation: guides, API reference and samples.", 362,
               "Docs Crew", "Writes and maintains the developer docs.", lambda t: [
            ("Fix broken links in the API reference", t, "quill-writer", TaskStatus.COMPLETED, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 12, 10, 6,
             "A link check runs on every change; 37 links fixed.", [], []),
            ("Add search to the docs site", t, "lumen-docs", TaskStatus.COMPLETED, TaskPriority.HIGH,
             TaskHorizon.MID, 40, 35, 25,
             "Full-text search across guides and reference.", [], []),
            ("Write the webhooks guide", t, "lumen-docs", TaskStatus.RUNNING, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 15, 10, None, None, [],
             [("lumen-docs", "progress", "Drafted delivery, retries and signature checks.", 9 * 24)]),
            ("Publish SDK reference pages", t, "quill-writer", TaskStatus.BLOCKED, TaskPriority.MEDIUM,
             TaskHorizon.MID, 20, 15, 11, None, [],
             [("quill-writer", "issue", "Waiting for the generated SDKs to settle their method names.", 11 * 24)]),
            ("Add a changelog page", t, "quill-writer", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.SHORT, 16, None, None, None, [], []),
            ("Version the API reference", t, "lumen-docs", TaskStatus.PENDING, TaskPriority.MEDIUM,
             TaskHorizon.MID, 22, None, None, None, [], []),
            ("Improve navigation on phones", t, "lumen-docs", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.MID, 18, None, None, None, [], []),
            ("Add Go code samples", t, "quill-writer", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 28, None, None, None, [], []),
            ("Translate the quick start", t, "lumen-docs", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 50, None, None, None, [], []),
            ("Review the style guide", t, "quill-writer", TaskStatus.PENDING, TaskPriority.LOW,
             TaskHorizon.LONG, 64, None, None, None, [], []),
        ]),
    }
    side = SideProjects([], [], [])
    for name, (folder, description, created, team_name, summary, specs) in plans.items():
        project = Project(name=name, root_path=str(parent / folder), description=description,
                          config={"demo": True}, created_at=ago(days=created), updated_at=ago(days=1))
        team = Team(name=team_name, mode=OrchestrationMode.COORDINATE, project_id=project.id,
                    status=TeamStatus.ACTIVE, summary=summary, created_at=ago(days=created - 1),
                    updated_at=ago(days=1))
        wall.add(project.id, specs(team), {}, tags=lambda _team: [])
        side.projects.append(project)
        side.teams.append(team)

    # The Codex session at work in the mobile app.
    mobile = next(project for project in side.projects if project.name == MOBILE)
    session, crew = _codex_session(
        mobile.id, MOBILE_ROOT, "Codex session: offline mode for the order list.", MOBILE_MEMBERS)
    _apply_live_state(crew.values())
    side.teams.append(session)
    side.agents.extend(crew.values())
    return side


def build_dataset(root_path: str) -> dict[str, list]:
    """Construct all demo rows as ORM instances, grouped by table.

    Returns a mapping ``table_label -> [orm rows]`` in FK-safe insertion order.
    All content is neutral English; no real project vocabulary appears anywhere.
    """
    project = Project(
        name=AURORA,
        root_path=root_path,
        description=(
            "Customer-facing web platform: authentication, dashboard, public API "
            "and supporting infrastructure."
        ),
        config={"demo": True, "stack": ["python", "react", "postgres"]},
        created_at=ago(days=45),
        updated_at=ago(hours=2),
    )
    pid = project.id

    # -- Teams -----------------------------------------------------------------
    team_core = Team(
        name="Platform Core",
        mode=OrchestrationMode.COORDINATE,
        project_id=pid,
        status=TeamStatus.ACTIVE,
        summary="Owns auth, API and core services.",
        created_at=ago(days=44),
        updated_at=ago(hours=3),
    )
    team_quality = Team(
        name="Quality Guild",
        mode=OrchestrationMode.ROUTE,
        project_id=pid,
        status=TeamStatus.ACTIVE,
        summary="Testing, review and documentation.",
        created_at=ago(days=40),
        updated_at=ago(hours=6),
    )
    # A Codex session: the adapter names the team after the root thread.
    team_codex, codex_crew = _codex_session(
        pid, CODEX_ROOT, "Codex session: public API error handling.", CODEX_MEMBERS)
    # Running workflow team (auto-tracked). Active so it shows in "Active Teams".
    wf_metrics_team = Team(
        name=f"workflow-{WF_METRICS}",
        mode=OrchestrationMode.ROUTE,
        project_id=pid,
        status=TeamStatus.ACTIVE,
        summary="Auto-tracked workflow run: aggregate API usage metrics.",
        config={"kind": "workflow", "workflow_run_id": WF_METRICS},
        created_at=ago(minutes=13),
        updated_at=ago(minutes=1),
    )
    # Completed-rich workflow team (drives the workflow observability detail page).
    wf_sdkgen_team = Team(
        name=f"workflow-{WF_SDKGEN}",
        mode=OrchestrationMode.ROUTE,
        project_id=pid,
        status=TeamStatus.COMPLETED,
        summary="Auto-tracked workflow run: generate API client SDKs.",
        config={"kind": "workflow", "workflow_run_id": WF_SDKGEN},
        created_at=ago(days=3, hours=5),
        updated_at=ago(days=3, hours=4),
        completed_at=ago(days=3, hours=4, minutes=45),
    )
    # Two light completed workflow teams (history depth).
    wf_fixtures_team = Team(
        name=f"workflow-{WF_FIXTURES}",
        mode=OrchestrationMode.ROUTE,
        project_id=pid,
        status=TeamStatus.COMPLETED,
        summary="Auto-tracked workflow run: build deterministic test fixtures.",
        config={"kind": "workflow", "workflow_run_id": WF_FIXTURES},
        created_at=ago(days=6, hours=2),
        updated_at=ago(days=6, hours=1),
        completed_at=ago(days=6, hours=1, minutes=52),
    )
    wf_apidiff_team = Team(
        name=f"workflow-{WF_APIDIFF}",
        mode=OrchestrationMode.ROUTE,
        project_id=pid,
        status=TeamStatus.COMPLETED,
        summary="Auto-tracked workflow run: diff API versions and draft changelog.",
        config={"kind": "workflow", "workflow_run_id": WF_APIDIFF},
        created_at=ago(days=9, hours=3),
        updated_at=ago(days=9, hours=2),
        completed_at=ago(days=9, hours=2, minutes=51),
    )
    # A completed CC-session container team (history, renders as time range).
    session_sid = "cd8423a5"
    session_team = Team(
        name=f"session-{session_sid}",
        mode=OrchestrationMode.COORDINATE,
        project_id=pid,
        status=TeamStatus.COMPLETED,
        summary="Earlier working session: dashboard polish and bug triage.",
        config={"kind": "session", "owner_session_id": f"{session_sid}-0000-4d00-9000-aurora0000aa"},
        created_at=ago(days=4, hours=7),
        updated_at=ago(days=4, hours=3),
        completed_at=ago(days=4, hours=3),
    )
    # An archived plain delivery squad (history).
    archived_team = Team(
        name="Onboarding Revamp Squad",
        mode=OrchestrationMode.COORDINATE,
        project_id=pid,
        status=TeamStatus.ARCHIVED,
        summary="Delivered the new user onboarding flow; archived after launch.",
        created_at=ago(days=15, hours=4),
        updated_at=ago(days=11),
        completed_at=ago(days=11),
    )

    all_teams = [
        team_core, team_quality, team_codex, wf_metrics_team, wf_sdkgen_team,
        wf_fixtures_team, wf_apidiff_team, session_team, archived_team,
    ]

    # -- Agents ----------------------------------------------------------------
    # Claude leaders (role=leader): two parallel CC sessions with distinct watermarks.
    # (name, team, status, model, current_task, trust)
    leader_specs = [
        ("atlas-lead", team_core, AgentStatus.BUSY, f"{CLAUDE_MAIN}[1m]",
         "Coordinating the authentication milestone", 0.90),
        ("nova-qa", team_quality, AgentStatus.WAITING, f"{CLAUDE_MAIN}[1m]",
         "Reviewing the checkout test plan", 0.83),
    ]
    # Worker agents (non-leader). ctx_pct populated for the live-looking ones.
    # (name, team, role, status, trust, model, current_task, cdays, ahours, ctx_pct)
    worker_specs = [
        ("orion-backend", team_core, "backend-engineer", AgentStatus.BUSY, 0.72,
         CLAUDE_HELPER, "Adding rate limiting to the public API", 19, 0.05, 34.2),
        ("corvus-backend", team_core, "backend-engineer", AgentStatus.WAITING, 0.69,
         CLAUDE_HELPER, "Draining the notification queue backlog", 17, 1.2, 21.0),
        ("vega-frontend", team_core, "frontend-engineer", AgentStatus.WAITING, 0.66,
         "", None, 17, 5, 12.4),
        ("lyra-infra", team_core, "infra-engineer", AgentStatus.OFFLINE, 0.51,
         CLAUDE_HELPER, None, 16, 30, None),
        ("sirius-reviewer", team_quality, "code-reviewer", AgentStatus.BUSY, 0.64,
         CLAUDE_HELPER, "Reviewing the notification service refactor", 15, 0.15, 28.6),
        ("mira-qa-eng", team_quality, "qa-engineer", AgentStatus.WAITING, 0.58,
         CLAUDE_HELPER, "Preparing the checkout e2e sandbox", 14, 3, 9.1),
        ("draco-docs", team_quality, "tech-writer", AgentStatus.OFFLINE, 0.47,
         "", None, 12, 48, None),
    ]

    agents: dict[str, Agent] = {}
    for name, team, status, model, cur, trust in leader_specs:
        ctx_tokens = LEADER_CTX_TOKENS[name]
        agents[name] = Agent(
            team_id=team.id,
            name=name,
            role="leader",
            status=status,
            trust_score=trust,
            model=model,
            current_task=cur,
            project_id=pid,
            source="hook",
            harness=HarnessId.CLAUDE_CODE,
            session_id=LEADER_SESSIONS[name],
            ctx_tokens=ctx_tokens,
            ctx_window=1_000_000,
            ctx_pct=round(ctx_tokens / 10_000, 1),
            ctx_measured_at=ago(minutes=2),
            created_at=_opened(LEADER_SESSIONS[name]),
            last_active_at=ago(minutes=2) if status is AgentStatus.BUSY else ago(hours=2),
        )
    for (name, team, role, status, trust, model, cur, cdays, ahours,
         ctx_pct) in worker_specs:
        agents[name] = Agent(
            team_id=team.id,
            name=name,
            role=role,
            status=status,
            trust_score=trust,
            model=model,
            current_task=cur,
            project_id=pid,
            source="hook",
            harness=HarnessId.CLAUDE_CODE,
            session_id=LEADER_SESSIONS["atlas-lead" if team is team_core else "nova-qa"],
            ctx_tokens=int(ctx_pct * 10_000) if ctx_pct is not None else None,
            ctx_window=1_000_000 if ctx_pct is not None else None,
            ctx_pct=ctx_pct,
            ctx_measured_at=ago(hours=ahours) if ctx_pct is not None else None,
            created_at=ago(days=cdays),
            last_active_at=ago(hours=ahours),
        )
    # The Codex session: the adapter names its root actor "Codex Leader" and keeps
    # each member's native nickname as the name, with the role beside it.
    agents.update(codex_crew)
    # Working state last: the same table --refresh-live applies later.
    _apply_live_state(agents.values())
    # Wire each team's leader.
    team_core.leader_agent_id = agents["atlas-lead"].id
    team_quality.leader_agent_id = agents["nova-qa"].id

    # -- Tasks + memos ---------------------------------------------------------
    # One row per top-level task. Day offsets are before NOW; "moved" is when the
    # task reached its current status (blocked / failed / completed). Memos carry
    # their own age in hours, so the task-wall digest has recent work, a running
    # task that went quiet 9 days ago (stale), a blocked and a failed one, and a
    # backlog with two items untouched for 30+ days (dormant).
    # (title, team, assignee, status, priority, horizon, created, started|None,
    #  moved|None, result, depends_on, [(author, memo_type, content, hours_ago)])
    task_specs = [
        ("Implement OAuth login flow", team_core, "orion-backend",
         TaskStatus.COMPLETED, TaskPriority.HIGH, TaskHorizon.SHORT, 14, 13, 10,
         "OAuth2 authorization-code flow shipped behind a feature flag.", [], [
             ("orion-backend", "progress", "Scaffolded provider config and callback route.", 13 * 24 - 6),
             ("atlas-lead", "decision", "Chose authorization-code flow over implicit for security.", 12 * 24),
             ("nova-qa", "summary", "Verified happy-path and token-refresh; approved for flag rollout.",
              10 * 24 + 2),
         ]),
        ("Design responsive dashboard layout", team_core, "vega-frontend",
         TaskStatus.COMPLETED, TaskPriority.MEDIUM, TaskHorizon.SHORT, 13, 12, 8,
         "Grid-based layout with mobile breakpoints merged.", [], [
             ("vega-frontend", "progress", "Built the 12-column grid and card primitives.", 11 * 24),
             ("vega-frontend", "issue", "Sidebar overlaps content below 360px; needs a breakpoint.", 9 * 24),
         ]),
        ("Set up CI pipeline for preview deploys", team_core, "lyra-infra",
         TaskStatus.COMPLETED, TaskPriority.HIGH, TaskHorizon.MID, 12, 11, 9,
         "Preview environments now spin up per pull request.", [], [
             ("lyra-infra", "progress", "Wired the build matrix and artifact cache.", 10 * 24 + 6),
             ("lyra-infra", "decision", "Ephemeral preview envs keyed by PR number.", 10 * 24),
             ("atlas-lead", "summary", "Preview deploys green across three sample PRs.", 9 * 24 + 1),
         ]),
        ("Harden password reset flow", team_core, "orion-backend",
         TaskStatus.COMPLETED, TaskPriority.HIGH, TaskHorizon.SHORT, 6, 5, 2,
         "Reset tokens are single-use, expire in 20 minutes and are rate limited.", [], [
             ("orion-backend", "progress", "Made reset tokens single-use and short-lived.", 3 * 24),
             ("nova-qa", "summary", "Replay and expiry cases pass; closing.", 2 * 24 + 1),
         ]),
        ("Add request tracing to worker jobs", team_core, "corvus-backend",
         TaskStatus.COMPLETED, TaskPriority.MEDIUM, TaskHorizon.MID, 8, 6, 4,
         "Every queued job now carries the trace id of the request that enqueued it.", [], [
             ("corvus-backend", "progress", "Propagated trace ids through the job envelope.", 5 * 24),
             ("corvus-backend", "summary", "Traces now span API request to worker completion.", 4 * 24 + 1),
         ]),
        ("Fix timezone bug in usage reports", team_quality, "vega-frontend",
         TaskStatus.COMPLETED, TaskPriority.MEDIUM, TaskHorizon.SHORT, 3, 2, 0.8,
         "Report buckets now use the account's timezone instead of the server's.", [], [
             ("vega-frontend", "issue", "Daily buckets split at server midnight, not the user's.", 40),
             ("vega-frontend", "summary", "Buckets follow the account timezone; regression test added.", 20),
         ]),
        ("Add rate limiting to the public API", team_core, "orion-backend",
         TaskStatus.RUNNING, TaskPriority.HIGH, TaskHorizon.SHORT, 6, 4, None, None, [], [
             ("orion-backend", "progress", "Token-bucket middleware drafted; tuning limits.", 3 * 24),
             ("orion-backend", "issue", "Bursty clients trip the limiter; trying a sliding window.", 26),
             ("orion-backend", "progress", "Sliding window in place; per-key limits load from config.", 0.8),
         ]),
        ("Harden public API error responses", team_codex, "Hypatia",
         TaskStatus.RUNNING, TaskPriority.HIGH, TaskHorizon.SHORT, 0.3, 0.25, None, None, [], [
             ("Codex Leader", "decision", "Use RFC 9457 problem+json for every 4xx and 5xx body.", 5),
             ("Hypatia", "progress", "Mapped 42 routes; 11 still return plain-text errors.", 0.4),
         ]),
        ("Draft incident runbook for API outages", team_quality, "mira-qa-eng",
         TaskStatus.RUNNING, TaskPriority.MEDIUM, TaskHorizon.SHORT, 2, 1, None, None, [], [
             ("mira-qa-eng", "progress", "Outlined detection, rollback and customer comms steps.", 3),
         ]),
        ("Migrate session store to Redis", team_core, "lyra-infra",
         TaskStatus.RUNNING, TaskPriority.MEDIUM, TaskHorizon.MID, 5, 3, None, None, [], [
             ("lyra-infra", "progress", "Provisioned Redis and dual-writing sessions.", 2 * 24),
             ("atlas-lead", "decision", "Cut over reads after a 24h shadow window.", 22),
         ]),
        ("Upgrade Postgres to 16 on staging", team_core, "lyra-infra",
         TaskStatus.RUNNING, TaskPriority.MEDIUM, TaskHorizon.MID, 16, 12, None, None, [], [
             ("lyra-infra", "progress", "Snapshot taken; replica upgrade rehearsed once.", 9 * 24),
         ]),
        ("Refactor notification service", team_core, "sirius-reviewer",
         TaskStatus.BLOCKED, TaskPriority.MEDIUM, TaskHorizon.MID, 9, 8, 7, None,
         ["Add rate limiting to the public API"], [
             ("sirius-reviewer", "issue", "Blocked on the rate-limit contract from the API task.", 7 * 24),
             ("atlas-lead", "decision", "Hold the refactor until the rate-limit contract lands.",
              6 * 24 + 20),
         ]),
        ("Fix flaky WebSocket reconnect", team_core, "orion-backend",
         TaskStatus.FAILED, TaskPriority.CRITICAL, TaskHorizon.SHORT, 9, 8, 6,
         "Reconnect storm reproduced but root cause not yet isolated.", [], [
             ("orion-backend", "issue", "Reconnect storm under network flaps; backoff insufficient.", 7 * 24),
             ("sirius-reviewer", "issue", "Repro is intermittent; needs a deterministic harness.", 6 * 24 + 8),
             ("atlas-lead", "summary", "Parked until a stable reproduction exists.", 6 * 24),
         ]),
        ("Write end-to-end tests for checkout", team_quality, "mira-qa-eng",
         TaskStatus.PENDING, TaskPriority.HIGH, TaskHorizon.SHORT, 4, None, None, None, [], [
             ("mira-qa-eng", "progress", "Drafted the cart-to-confirmation scenario matrix.", 3 * 24),
             ("mira-qa-eng", "issue", "Needs a seeded payment sandbox for deterministic runs.", 2 * 24),
         ]),
        ("Document REST API with OpenAPI", team_quality, "draco-docs",
         TaskStatus.PENDING, TaskPriority.MEDIUM, TaskHorizon.MID, 3, None, None, None, [], [
             ("draco-docs", "progress", "Imported existing routes into an OpenAPI skeleton.", 2 * 24 + 4),
             ("nova-qa", "decision", "Generate the client stubs from the spec, not by hand.", 2 * 24),
         ]),
        ("Consolidate feature flag configuration", team_core, "vega-frontend",
         TaskStatus.PENDING, TaskPriority.MEDIUM, TaskHorizon.MID, 10, None, None, None, [], []),
        ("Optimize image asset loading", team_quality, "vega-frontend",
         TaskStatus.PENDING, TaskPriority.LOW, TaskHorizon.LONG, 3, None, None, None, [], [
             ("vega-frontend", "progress", "Audited hero images; candidates for lazy loading.", 2 * 24 + 8),
         ]),
        ("Add audit log export for admins", team_core, "corvus-backend",
         TaskStatus.PENDING, TaskPriority.MEDIUM, TaskHorizon.LONG, 18, None, None, None, [], []),
        ("Evaluate edge caching for the public API", team_core, "lyra-infra",
         TaskStatus.PENDING, TaskPriority.LOW, TaskHorizon.LONG, 24, None, None, None, [], [
             ("lyra-infra", "progress", "Listed candidate routes by cache hit potential.", 20 * 24),
         ]),
        ("Remove legacy v2 REST endpoints", team_core, "orion-backend",
         TaskStatus.PENDING, TaskPriority.LOW, TaskHorizon.LONG, 41, None, None, None, [], []),
        ("Localize onboarding emails", team_quality, "draco-docs",
         TaskStatus.PENDING, TaskPriority.LOW, TaskHorizon.LONG, 35, None, None, None, [], []),
    ]
    descriptions = {
        "Implement OAuth login flow": "Third-party sign-in with PKCE; no stored passwords.",
        "Design responsive dashboard layout": "One layout from phone to wide desktop.",
        "Set up CI pipeline for preview deploys": "A preview environment for every pull request.",
        "Harden password reset flow": "Rate-limited, single-use reset tokens that expire in 20 minutes.",
        "Add request tracing to worker jobs": "Carry the request trace id into queued jobs.",
        "Fix timezone bug in usage reports": "Daily buckets must follow the account timezone.",
        "Add rate limiting to the public API": "Per-key limits with a sliding window; 429 with Retry-After.",
        "Harden public API error responses": "Consistent problem+json bodies for every error status.",
        "Draft incident runbook for API outages": "Detection, rollback and customer communication steps.",
        "Migrate session store to Redis": "Move sessions off Postgres; dual-write, then cut over reads.",
        "Upgrade Postgres to 16 on staging": "Rehearse the major upgrade on staging before production.",
        "Refactor notification service": "Rate-limit contract first, then split delivery from templating.",
        "Fix flaky WebSocket reconnect": "Clients reconnect in a storm after network flaps.",
        "Write end-to-end tests for checkout": "Cart to confirmation against a seeded payment sandbox.",
        "Document REST API with OpenAPI": "One spec that the client SDKs are generated from.",
        "Consolidate feature flag configuration": "One source for flags instead of three config files.",
        "Optimize image asset loading": "Responsive sizes and lazy loading below the fold.",
        "Add audit log export for admins": "CSV and JSON export of the admin audit trail.",
        "Evaluate edge caching for the public API": "Which read routes can be cached at the edge.",
        "Remove legacy v2 REST endpoints": "Retire v2 once the last clients move to v3.",
        "Localize onboarding emails": "Translate the welcome series into the top five locales.",
    }
    wall = TaskWall()
    wall.add(pid, task_specs, descriptions, tags=lambda team: ["frontend"] if team is team_quality else ["backend"])
    side = _side_projects(Path(root_path).parent, wall)
    tasks, memos = wall.tasks, wall.memos

    # -- Reports ---------------------------------------------------------------
    reports = [
        Report(
            project_id=pid,
            author="atlas-lead",
            topic="OAuth Integration Design",
            report_type="design",
            date=ago(days=13).strftime("%Y-%m-%d"),
            task_id=tasks["Implement OAuth login flow"].id,
            team_id=team_core.id,
            content=(
                "# OAuth Integration Design\n\n"
                "## Goal\n"
                "Add third-party sign-in without storing user passwords.\n\n"
                "## Approach\n"
                "Use the authorization-code flow with PKCE. Tokens are stored "
                "server-side; the browser only ever holds a short-lived session "
                "cookie.\n\n"
                "## Risks\n"
                "- Provider outages must degrade gracefully to email login.\n"
                "- Refresh tokens require rotation and revocation support.\n"
            ),
            created_at=ago(days=13),
        ),
        Report(
            project_id=pid,
            author="nova-qa",
            topic="Q3 Performance Audit",
            report_type="analysis",
            date=ago(days=5).strftime("%Y-%m-%d"),
            task_id=tasks["Optimize image asset loading"].id,
            team_id=team_quality.id,
            content=(
                "# Q3 Performance Audit\n\n"
                "## Summary\n"
                "Largest Contentful Paint is dominated by unoptimized hero images.\n\n"
                "## Findings\n"
                "1. Hero images ship at 3x the required resolution.\n"
                "2. No lazy loading below the fold.\n"
                "3. Session lookups add ~40ms; Redis migration should help.\n\n"
                "## Recommendation\n"
                "Adopt responsive image sizes and defer off-screen assets.\n"
            ),
            created_at=ago(days=5),
        ),
    ]

    # -- Meeting + messages ----------------------------------------------------
    meeting = Meeting(
        team_id=team_core.id,
        topic="Sprint Planning: Authentication Milestone",
        status=MeetingStatus.CONCLUDED,
        participants=["atlas-lead", "orion-backend", "vega-frontend", "nova-qa"],
        project_id=pid,
        meta_json={"template": "standup", "rounds": 2},
        created_at=ago(days=6, hours=2),
        concluded_at=ago(days=6, hours=1),
    )
    msg_specs = [
        ("atlas-lead", 1, "Focus this sprint: rate limiting and the Redis session cutover."),
        ("orion-backend", 1, "Rate limiter is drafted; bursty clients still trip it."),
        ("vega-frontend", 1, "Dashboard layout is merged; I can pick up image optimization next."),
        ("nova-qa", 1, "I'll block out the checkout end-to-end suite once the sandbox is ready."),
        ("atlas-lead", 2, "Agreed. Notification refactor stays blocked on the rate-limit contract."),
        ("orion-backend", 2, "I'll publish the limiter contract by Thursday so the refactor can start."),
    ]
    meeting_msgs = [
        MeetingMessage(
            meeting_id=meeting.id,
            agent_id=agents[name].id,
            agent_name=name,
            content=content,
            round_number=rnd,
            timestamp=ago(days=6, hours=2) + timedelta(minutes=5 * i),
        )
        for i, (name, rnd, content) in enumerate(msg_specs)
    ]

    # -- Agent activities (fills swimlanes / analytics; spans the last ~20h) ----
    # Per-agent (tool, input) rotation. All neutral Aurora-flavoured operations.
    activity_scripts: dict[str, list[tuple[str, str]]] = {
        "orion-backend": [
            ("Read", "src/api/routes/auth.py"),
            ("Grep", "rate_limit in src/api"),
            ("Edit", "src/api/middleware/rate_limit.py"),
            ("Bash", "pytest tests/api/test_rate_limit.py -q"),
            ("Read", "src/api/deps.py"),
            ("Edit", "src/api/routes/public.py"),
            ("Bash", "ruff check src/api"),
            ("Write", "docs/rate-limit-contract.md"),
        ],
        "corvus-backend": [
            ("Read", "src/workers/notifications.py"),
            ("Bash", "python -m aurora.worker drain --queue notifications"),
            ("Edit", "src/workers/notifications.py"),
            ("Grep", "TODO in src/workers"),
            ("Read", "src/queue/backend.py"),
            ("Bash", "pytest tests/workers -q"),
        ],
        "vega-frontend": [
            ("Read", "web/src/components/DashboardGrid.tsx"),
            ("Edit", "web/src/components/HeroImage.tsx"),
            ("Bash", "npm run build"),
            ("Grep", "srcSet in web/src"),
            ("Edit", "web/src/styles/layout.css"),
            ("Bash", "npm run test -- HeroImage"),
        ],
        "sirius-reviewer": [
            ("Read", "src/services/notification_service.py"),
            ("Grep", "publish( in src/services"),
            ("Read", "src/services/dispatcher.py"),
            ("Edit", "src/services/notification_service.py"),
            ("Bash", "pytest tests/services/test_notification.py -q"),
        ],
        "mira-qa-eng": [
            ("Read", "tests/e2e/checkout.spec.ts"),
            ("Write", "tests/e2e/fixtures/payment_sandbox.ts"),
            ("Bash", "npx playwright test checkout --project=chromium"),
            ("Grep", "await page in tests/e2e"),
            ("Edit", "tests/e2e/checkout.spec.ts"),
        ],
        "atlas-lead": [
            ("Read", "docs/architecture.md"),
            ("Bash", "git log --oneline -20"),
            ("Grep", "milestone in docs"),
            ("Read", "src/api/routes/auth.py"),
        ],
    }
    # Deterministic spread: for agent index a, its i-th activity lands
    # (base + i*step) hours ago, jittered by agent so lanes interleave.
    activities: list[AgentActivity] = []
    error_slots = {("orion-backend", 3), ("mira-qa-eng", 2), ("sirius-reviewer", 4)}
    for a_idx, (aname, script) in enumerate(activity_scripts.items()):
        agent = agents[aname]
        # ~22 activities each, cycling the script; newest ~4 min ago.
        for i in range(22):
            tool, inp = script[i % len(script)]
            minutes_ago = 4 + a_idx * 7 + i * 52  # spreads across ~19h
            status = "error" if (aname, i % len(script)) in error_slots and i < len(script) else "completed"
            activities.append(AgentActivity(
                agent_id=agent.id,
                session_id=f"sess-{aname}",
                tool_name=tool,
                input_summary=inp,
                output_summary="" if status == "error" else "ok",
                duration_ms=800 + (i * 137 % 5200) + a_idx * 60,
                status=status,
                error="Command exited with a non-zero status." if status == "error" else None,
                timestamp=ago(minutes=minutes_ago),
            ))

    # -- Workflow runs + per-agent telemetry -----------------------------------
    # Phase indexes are 1-based: 0 means the phase is not known yet, and the swim
    # lane files such agents under "Phase pending".
    # Agent states are the ones the workflow JSON writes (a failed agent is "error").
    # (A) Completed-rich run - 4 phases, 7 fan-out agents, one FAILED lane.
    sdk_phases = [
        {"index": 1, "title": "Analyze API surface"},
        {"index": 2, "title": "Generate service clients"},
        {"index": 3, "title": "Run integration checks"},
        {"index": 4, "title": "Assemble release bundle"},
    ]
    # (label, phase_index, phase_title, state, tokens, tool_calls, dur_ms, prompt, result)
    sdk_agent_specs = [
        ("scan:endpoints", 1, "Analyze API surface", "done", 48_200, 14, 171_000,
         "Enumerate REST endpoints from the OpenAPI schema.",
         "Catalogued 42 endpoints across 9 resource groups."),
        ("gen:typescript", 2, "Generate service clients", "done", 61_200, 19, 204_000,
         "Generate the TypeScript client from the schema.",
         "Emitted a typed client with 42 methods and models."),
        ("gen:python", 2, "Generate service clients", "done", 57_800, 18, 198_000,
         "Generate the Python client from the schema.",
         "Emitted an async Python client and pydantic models."),
        ("gen:go", 2, "Generate service clients", "done", 52_100, 16, 182_000,
         "Generate the Go client from the schema.",
         "Emitted a Go client with typed request builders."),
        ("test:contract", 3, "Run integration checks", "error", 39_400, 21, 142_000,
         "Validate the generated clients against the contract suite.",
         "Contract mismatch on pagination params; 3 checks failed."),
        ("test:smoke", 3, "Run integration checks", "done", 33_600, 12, 121_000,
         "Run smoke tests against a mock server.",
         "All smoke tests passed against the mock server."),
        ("reduce:bundle", 4, "Assemble release bundle", "done", 44_900, 15, 158_000,
         "Merge the clients, lint, and assemble the release bundle.",
         "Bundled three clients; lint clean; artifact produced."),
    ]
    sdk_start = ago(days=3, hours=5)
    wf_sdkgen = WorkflowRun(
        wf_id=WF_SDKGEN,
        project_id=pid,
        team_id=wf_sdkgen_team.id,
        name="Generate API client SDKs",
        status="completed",
        source="hook+file",
        phases=sdk_phases,
        planned_agent_count=7,
        agent_count=len(sdk_agent_specs),
        total_tokens=sum(s[4] for s in sdk_agent_specs),
        total_tool_calls=sum(s[5] for s in sdk_agent_specs),
        duration_ms=905_000,
        summary="Generated TypeScript, Python and Go clients; one contract check failed and was triaged.",
        script_path="/workspace/aurora-web/workflows/sdkgen.js",
        started_at=sdk_start,
        completed_at=ago(days=3, hours=4, minutes=45),
        created_at=sdk_start,
        updated_at=ago(days=3, hours=4),
    )
    wf_sdkgen_agents = [
        WorkflowAgent(
            run_id=WF_SDKGEN, wf_id=WF_SDKGEN, project_id=pid,
            cc_agent_id=_cc_id(WF_SDKGEN, i),
            label=label, phase_index=pidx, phase_title=ptitle,
            model=f"{CLAUDE_MAIN}[1m]", state=state,
            tokens=tokens, tool_calls=tool_calls, duration_ms=dur,
            last_tool_name="Bash" if "test" in label else "Write",
            last_tool_summary=result[:80],
            prompt_preview=prompt, result_preview=result,
            started_at=sdk_start + timedelta(seconds=30 * i),
            queued_at=sdk_start,
            last_activity_at=sdk_start + timedelta(milliseconds=dur),
            created_at=sdk_start,
            updated_at=ago(days=3, hours=4),
        )
        for i, (label, pidx, ptitle, state, tokens, tool_calls, dur, prompt, result)
        in enumerate(sdk_agent_specs)
    ]

    # (B) Running run - 3 phases, 5 fan-out agents, 4 still in-flight.
    metrics_phases = [
        {"index": 1, "title": "Collect usage metrics"},
        {"index": 2, "title": "Aggregate per-endpoint stats"},
        {"index": 3, "title": "Publish dashboard export"},
    ]
    # (label, phase_index, phase_title, state, tokens, tool_calls, dur_ms, prompt, result)
    metrics_agent_specs = [
        ("collect:logs", 1, "Collect usage metrics", "done", 28_700, 9, 96_000,
         "Ingest raw request logs from the metrics bucket.",
         "Ingested 6 log shards (~2.1M rows)."),
        ("aggregate:shard-a", 2, "Aggregate per-endpoint stats", "running", 14_300, 6, None,
         "Aggregate per-endpoint latency for shard A.", ""),
        ("aggregate:shard-b", 2, "Aggregate per-endpoint stats", "running", 12_900, 5, None,
         "Aggregate per-endpoint latency for shard B.", ""),
        ("aggregate:shard-c", 2, "Aggregate per-endpoint stats", "progress", 9_800, 4, None,
         "Aggregate per-endpoint latency for shard C.", ""),
        ("publish:export", 3, "Publish dashboard export", "queued", 0, 0, None,
         "Publish the aggregated export to the dashboard store.", ""),
    ]
    metrics_start = ago(minutes=12)
    wf_metrics = WorkflowRun(
        wf_id=WF_METRICS,
        project_id=pid,
        team_id=wf_metrics_team.id,
        name="Aggregate API usage metrics",
        status="running",
        source="hook",
        phases=metrics_phases,
        planned_agent_count=5,
        agent_count=len(metrics_agent_specs),
        total_tokens=0,
        total_tool_calls=sum(s[5] for s in metrics_agent_specs),
        live_tokens=sum(s[4] for s in metrics_agent_specs),
        duration_ms=None,
        summary="In progress: aggregating per-endpoint usage across three shards.",
        script_path="/workspace/aurora-web/workflows/metrics.js",
        started_at=metrics_start,
        last_activity_at=ago(minutes=1),
        created_at=metrics_start,
        updated_at=ago(minutes=1),
    )
    # Members of the running workflow team, as the hooks register them: one row per
    # fan-out agent, named after its agent id, linked to its telemetry row. The
    # collector already finished (offline); the export is still queued (waiting).
    metrics_member_agents: list[Agent] = []
    for i, (label, _pidx, _pt, state, *_rest) in enumerate(metrics_agent_specs):
        cc_id = _cc_id(WF_METRICS, i)
        metrics_member_agents.append(Agent(
            team_id=wf_metrics_team.id,
            name=f"wf-{cc_id[:10]}",
            role="workflow-subagent",
            status=(AgentStatus.BUSY if state in ("running", "progress")
                    else AgentStatus.OFFLINE if state == "done" else AgentStatus.WAITING),
            trust_score=0.6,
            model="",
            current_task=label if state != "done" else None,
            project_id=pid,
            source="hook",
            harness=HarnessId.CLAUDE_CODE,
            session_id=LEADER_SESSIONS["atlas-lead"],
            cc_tool_use_id=cc_id,
            created_at=metrics_start + timedelta(seconds=20 * i),
            last_active_at=ago(minutes=1) if state != "done" else ago(minutes=10),
        ))
    wf_metrics_agents = [
        WorkflowAgent(
            run_id=WF_METRICS, wf_id=WF_METRICS, project_id=pid,
            cc_agent_id=_cc_id(WF_METRICS, i),
            os_agent_id=metrics_member_agents[i].id,
            label=label, phase_index=pidx, phase_title=ptitle,
            model=f"{CLAUDE_MAIN}[1m]", state=state,
            tokens=tokens, tool_calls=tool_calls, duration_ms=dur,
            last_tool_name="Bash" if state in ("running", "progress") else ("Read" if state == "done" else ""),
            last_tool_summary="aggregating..." if state in ("running", "progress") else result[:80],
            prompt_preview=prompt, result_preview=result,
            started_at=metrics_start + timedelta(seconds=20 * i) if state != "queued" else None,
            queued_at=metrics_start,
            last_activity_at=ago(minutes=1) if state in ("running", "progress") else (
                metrics_start + timedelta(milliseconds=dur or 0) if state == "done" else None),
            created_at=metrics_start,
            updated_at=ago(minutes=1),
        )
        for i, (label, pidx, ptitle, state, tokens, tool_calls, dur, prompt, result)
        in enumerate(metrics_agent_specs)
    ]

    # (C) + (D) light completed runs for history depth.
    fix_start = ago(days=6, hours=2)
    wf_fixtures = WorkflowRun(
        wf_id=WF_FIXTURES, project_id=pid, team_id=wf_fixtures_team.id,
        name="Build deterministic test fixtures", status="completed", source="hook+file",
        phases=[{"index": 1, "title": "Extract schema"}, {"index": 2, "title": "Emit fixtures"}],
        planned_agent_count=2, agent_count=2, total_tokens=71_400, total_tool_calls=23,
        duration_ms=452_000, summary="Generated deterministic fixtures for the checkout suite.",
        script_path="/workspace/aurora-web/workflows/fixtures.js",
        started_at=fix_start, completed_at=ago(days=6, hours=1, minutes=52),
        created_at=fix_start, updated_at=ago(days=6, hours=1),
    )
    wf_fixtures_agents = [
        WorkflowAgent(
            run_id=WF_FIXTURES, wf_id=WF_FIXTURES, project_id=pid,
            cc_agent_id=_cc_id(WF_FIXTURES, i), label=label,
            phase_index=i + 1, phase_title=ptitle, model=f"{CLAUDE_MAIN}[1m]",
            state="done", tokens=tokens, tool_calls=tc, duration_ms=dur,
            last_tool_name="Write", prompt_preview=prompt, result_preview=result,
            started_at=fix_start + timedelta(seconds=15 * i), queued_at=fix_start,
            last_activity_at=fix_start + timedelta(milliseconds=dur),
            created_at=fix_start, updated_at=ago(days=6, hours=1),
        )
        for i, (label, ptitle, tokens, tc, dur, prompt, result) in enumerate([
            ("extract:models", "Extract schema", 34_100, 10, 214_000,
             "Extract entity models from the database schema.", "Extracted 18 entity models."),
            ("emit:fixtures", "Emit fixtures", 37_300, 13, 238_000,
             "Emit deterministic JSON fixtures for each model.", "Emitted 18 fixture files."),
        ])
    ]
    diff_start = ago(days=9, hours=3)
    wf_apidiff = WorkflowRun(
        wf_id=WF_APIDIFF, project_id=pid, team_id=wf_apidiff_team.id,
        name="Diff API versions and draft changelog", status="completed", source="hook+file",
        phases=[{"index": 1, "title": "Diff API versions"}, {"index": 2, "title": "Write changelog"}],
        planned_agent_count=3, agent_count=3, total_tokens=96_800, total_tool_calls=31,
        duration_ms=548_000, summary="Diffed v3 vs v4 and drafted a migration changelog.",
        script_path="/workspace/aurora-web/workflows/apidiff.js",
        started_at=diff_start, completed_at=ago(days=9, hours=2, minutes=51),
        created_at=diff_start, updated_at=ago(days=9, hours=2),
    )
    wf_apidiff_agents = [
        WorkflowAgent(
            run_id=WF_APIDIFF, wf_id=WF_APIDIFF, project_id=pid,
            cc_agent_id=_cc_id(WF_APIDIFF, i), label=label,
            phase_index=pidx, phase_title=ptitle, model=f"{CLAUDE_MAIN}[1m]",
            state="done", tokens=tokens, tool_calls=tc, duration_ms=dur,
            last_tool_name="Write", prompt_preview=prompt, result_preview=result,
            started_at=diff_start + timedelta(seconds=15 * i), queued_at=diff_start,
            last_activity_at=diff_start + timedelta(milliseconds=dur),
            created_at=diff_start, updated_at=ago(days=9, hours=2),
        )
        for i, (label, pidx, ptitle, tokens, tc, dur, prompt, result) in enumerate([
            ("diff:v3", 1, "Diff API versions", 31_200, 9, 168_000,
             "Diff the v3 and v4 OpenAPI schemas.", "Found 11 breaking and 24 additive changes."),
            ("diff:v4", 1, "Diff API versions", 28_600, 8, 151_000,
             "Classify the changes by severity.", "Classified 35 changes across 6 resources."),
            ("write:changelog", 2, "Write changelog", 37_000, 14, 229_000,
             "Draft a migration changelog from the diff.", "Drafted a changelog with a migration guide."),
        ])
    ]

    workflow_runs = [wf_sdkgen, wf_metrics, wf_fixtures, wf_apidiff]
    workflow_agents = (
        wf_sdkgen_agents + wf_metrics_agents + wf_fixtures_agents + wf_apidiff_agents
    )

    # -- Ecosystem profiles (18 real public repos, neutral metadata) -----------
    # (repo_full_name, name, owner, stars, language, topics, category, score,
    #  one_line, pushed_days_ago, homepage, status)
    eco_specs = [
        ("fastapi/fastapi", "fastapi", "fastapi", 78_400, "Python",
         ["web", "api", "asgi"], "web-framework", 9,
         "High-performance ASGI web framework with type-driven validation.",
         1, "https://fastapi.tiangolo.com", "active"),
        ("vitejs/vite", "vite", "vitejs", 68_900, "TypeScript",
         ["build-tool", "frontend", "esm"], "build-tooling", 9,
         "Next-generation frontend build tool with instant HMR.", 1, "https://vitejs.dev", "active"),
        ("microsoft/playwright", "playwright", "microsoft", 66_100, "TypeScript",
         ["testing", "e2e", "browser"], "testing", 8,
         "Cross-browser end-to-end testing and automation framework.", 2, "https://playwright.dev", "active"),
        ("pallets/flask", "flask", "pallets", 68_200, "Python",
         ["web", "wsgi", "microframework"], "web-framework", 7,
         "Lightweight WSGI web application framework.", 4, "https://flask.palletsprojects.com", "active"),
        ("encode/httpx", "httpx", "encode", 13_600, "Python",
         ["http-client", "async"], "http-client", 7,
         "A fully featured HTTP client with sync and async support.", 3, "https://www.python-httpx.org", "active"),
        ("pydantic/pydantic", "pydantic", "pydantic", 22_100, "Python",
         ["validation", "typing", "serialization"], "data-validation", 9,
         "Data validation using Python type hints.", 1, "https://docs.pydantic.dev", "active"),
        ("sqlalchemy/sqlalchemy", "sqlalchemy", "sqlalchemy", 9_800, "Python",
         ["orm", "sql", "database"], "orm", 8,
         "The database toolkit and ORM for Python.", 2, "https://www.sqlalchemy.org", "active"),
        ("redis/redis", "redis", "redis", 67_300, "C",
         ["cache", "database", "in-memory"], "infrastructure", 8,
         "In-memory data store used as a cache, database and message broker.", 1, "https://redis.io", "active"),
        ("vercel/next.js", "next.js", "vercel", 128_400, "JavaScript",
         ["react", "ssr", "framework"], "web-framework", 8,
         "The React framework for production-grade web apps.", 1, "https://nextjs.org", "active"),
        ("facebook/react", "react", "facebook", 232_900, "JavaScript",
         ["ui", "library", "frontend"], "ui-library", 9,
         "A JavaScript library for building user interfaces.", 1, "https://react.dev", "active"),
        ("tailwindlabs/tailwindcss", "tailwindcss", "tailwindlabs", 84_600, "TypeScript",
         ["css", "styling", "utility-first"], "styling", 8,
         "A utility-first CSS framework for rapid UI development.", 1, "https://tailwindcss.com", "active"),
        ("astral-sh/ruff", "ruff", "astral-sh", 33_700, "Rust",
         ["linter", "python", "formatter"], "linting", 9,
         "An extremely fast Python linter and formatter, written in Rust.", 1, "https://docs.astral.sh/ruff", "active"),
        ("pytest-dev/pytest", "pytest", "pytest-dev", 12_300, "Python",
         ["testing", "framework"], "testing", 8,
         "The mature, full-featured Python testing framework.", 2, "https://pytest.org", "active"),
        ("python/mypy", "mypy", "python", 18_900, "Python",
         ["typing", "static-analysis"], "type-checking", 7,
         "Optional static typing and type checking for Python.", 3, "https://mypy-lang.org", "active"),
        ("prettier/prettier", "prettier", "prettier", 49_800, "JavaScript",
         ["formatter", "code-style"], "formatting", 7,
         "An opinionated code formatter for many languages.", 5, "https://prettier.io", "active"),
        ("tokio-rs/tokio", "tokio", "tokio-rs", 27_400, "Rust",
         ["async", "runtime", "networking"], "runtime", 8,
         "An asynchronous runtime for building reliable network apps in Rust.", 2, "https://tokio.rs", "active"),
        ("denoland/deno", "deno", "denoland", 98_100, "Rust",
         ["runtime", "javascript", "typescript"], "runtime", 7,
         "A modern, secure runtime for JavaScript and TypeScript.", 1, "https://deno.com", "active"),
        ("honojs/hono", "hono", "honojs", 21_600, "TypeScript",
         ["web", "edge", "framework"], "web-framework", 7,
         "A small, fast web framework for the edge.", 1, "https://hono.dev", "archived"),
    ]
    eco_profiles = []
    for (full, name, owner, stars, lang, topics, category, score, one_line,
         pushed_days, homepage, status) in eco_specs:
        eco_profiles.append(EcosystemRepoProfile(
            project_id=pid,
            repo_full_name=full,
            name=name,
            owner=owner,
            description=one_line,
            stars=stars,
            language=lang,
            topics=topics,
            homepage=homepage,
            last_commit_at=ago(days=pushed_days),
            needs_deep_review=stars < 15_000,
            relevance_category=category,
            relevance_score=score,
            one_line_summary=one_line,
            description_excerpt=one_line,
            pushed_at=ago(days=pushed_days),
            is_archived=(status == "archived"),
            is_active=(status == "active"),
            last_active_status=status,
            source_kind="github",
            primary_source="github",
            canonical_id=f"github/{full}",
            popularity_percentile=round(min(1.0, stars / 250_000), 3),
            first_seen_at=ago(days=20),
            last_scanned_at=ago(hours=6),
        ))

    # -- Events (time-spread across the last ~3 weeks) -------------------------
    events: list[Event] = []

    def ev(days: float, etype: EventType, source: str, data: dict,
           entity_id: str | None = None, entity_type: str | None = None,
           snapshot: dict | None = None) -> None:
        events.append(Event(
            type=etype, source=source, data=data,
            entity_id=entity_id, entity_type=entity_type,
            state_snapshot=snapshot, timestamp=ago(days=days),
        ))

    # System + team + agent lifecycle
    ev(365, EventType.SYSTEM_STARTED, "system", {"version": "demo"})
    for team in (team_core, team_quality, archived_team, team_codex, *side.teams):
        ev(_delta_days(team.created_at), EventType.TEAM_CREATED, "hook" if team.config else "api",
           {"name": team.name, **({"kind": "session"} if team.config else {})}, team.id, "team", {"name": team.name})
    for a in [*agents.values(), *side.agents]:
        codex = {"harness": "codex"} if a.harness is HarnessId.CODEX else {}
        ev(_delta_days(a.created_at), EventType.AGENT_CREATED, "hook",
           {"name": a.name, "role": a.role, **codex}, a.id, "agent", {"name": a.name})

    # Task lifecycle: creation, then every status change. The task wall digest
    # reads status changes from task.updated events (the repository's own event
    # for an update), so each change is written in that shape too.
    legacy_status_events = {
        TaskStatus.RUNNING: EventType.TASK_STARTED,
        TaskStatus.COMPLETED: EventType.TASK_COMPLETED,
        TaskStatus.BLOCKED: EventType.TASK_BLOCKED,
        TaskStatus.FAILED: EventType.TASK_FAILED,
    }
    for title, t in tasks.items():
        ev(_delta_days(t.created_at),
           EventType.TASK_CREATED, "api", {"title": title}, t.id, "task",
           {"title": title, "status": "pending"})
    for t, status, at in wall.status_changes:
        ev(_delta_days(at), EventType.TASK_UPDATED, "repository",
           {"task_id": t.id, "changes": ["status"]}, t.id, "task",
           {"status": status.value, "assigned_to": t.assigned_to, "title": t.title})
        ev(_delta_days(at), legacy_status_events[status], "hook", {"title": t.title}, t.id,
           "task", {"title": t.title, "status": status.value})

    # Agent status changes
    ev(2, EventType.AGENT_STATUS_CHANGED, "hook", {"to": "offline"},
       agents["draco-docs"].id, "agent", {"status": "offline"})
    ev(1.3, EventType.AGENT_STATUS_CHANGED, "hook", {"to": "offline"},
       agents["lyra-infra"].id, "agent", {"status": "offline"})
    ev(0.3, EventType.AGENT_STATUS_CHANGED, "hook", {"to": "busy"},
       agents["orion-backend"].id, "agent", {"status": "busy"})

    # Meeting events
    ev(6.08, EventType.MEETING_STARTED, "api", {"topic": meeting.topic},
       meeting.id, "meeting", {"topic": meeting.topic})
    ev(6.04, EventType.MEETING_CONCLUDED, "api", {"topic": meeting.topic},
       meeting.id, "meeting", {"status": "concluded"})

    # Workflow observability events for each run.
    for run, team, planned in (
        (wf_sdkgen, wf_sdkgen_team, 7),
        (wf_fixtures, wf_fixtures_team, 2),
        (wf_apidiff, wf_apidiff_team, 3),
    ):
        base = _delta_days(run.started_at)
        ev(base, EventType.WORKFLOW_PLANNED, "hook",
           {"wf_id": run.wf_id, "planned_agents": planned}, team.id, "team", {"status": "planned"})
        ev(base - 0.002, EventType.WORKFLOW_STARTED, "hook",
           {"wf_id": run.wf_id}, team.id, "team", {"status": "running"})
        ev(_delta_days(run.completed_at), EventType.WORKFLOW_COMPLETED, "file",
           {"wf_id": run.wf_id, "agent_count": run.agent_count, "total_tokens": run.total_tokens},
           team.id, "team", {"status": "completed"})
    # Running workflow - planned + started only (still in flight).
    ev(_delta_days(wf_metrics.started_at), EventType.WORKFLOW_PLANNED, "hook",
       {"wf_id": WF_METRICS, "planned_agents": 5}, wf_metrics_team.id, "team", {"status": "planned"})
    ev(_delta_days(wf_metrics.started_at) - 0.001, EventType.WORKFLOW_STARTED, "hook",
       {"wf_id": WF_METRICS}, wf_metrics_team.id, "team", {"status": "running"})

    # A couple of decision + channel events for texture
    ev(10.5, EventType.DECISION_APPROACH_CHOSEN, "api",
       {"choice": "authorization-code flow"},
       tasks["Implement OAuth login flow"].id, "task", None)
    ev(0.9, EventType.CHANNEL_MESSAGE, "api",
       {"channel": "team:Platform Core", "sender": "atlas-lead"}, None, None, None)

    # -- Briefings: decisions waiting on the user ------------------------------
    # Three pending (the Pending page's Decisions tab and the notice that counts
    # them) and one answered. Newest first matters: the notice quotes the newest.
    briefings = [
        LeaderBriefing(
            id=_uuid("briefing:cdn"),
            # The notice quotes the newest title in 16 characters and ends the sentence
            # itself: keep it short, without its own punctuation.
            title="Adopt a CDN",
            description=(
                "The performance audit traced most of the slow first paint to static "
                "assets served by the app servers. A CDN also takes that traffic off "
                "the API hosts."
            ),
            options=(
                "A) Keep serving assets from the app servers. "
                "B) Put a managed CDN in front of /static. "
                "C) Run our own caching proxy."
            ),
            recommendation="B: about 40% faster first paint in the audit, around $60 a month at current traffic.",
            urgency="medium",
            project_id=pid,
            tags=["performance", "infra"],
            created_at=ago(hours=3),
        ),
        LeaderBriefing(
            id=_uuid("briefing:v2"),
            title="Approve removing the v2 REST endpoints",
            description=(
                "v2 traffic is under 1% and comes from three known API keys. Removing "
                "it is a breaking change for those clients."
            ),
            options=(
                "A) Remove v2 next release with a 30-day notice to the three clients. "
                "B) Keep v2 read-only for another quarter."
            ),
            recommendation="A: the three clients have a v3 migration guide already.",
            urgency="high",
            project_id=pid,
            tags=["api", "breaking-change"],
            created_at=ago(days=1, hours=2),
        ),
        LeaderBriefing(
            id=_uuid("briefing:cutover"),
            title="Pick the Redis session cutover window",
            description=(
                "Dual writes have run clean for two days. Moving reads to Redis logs "
                "out sessions that are older than the shadow window."
            ),
            options="A) Tuesday 02:00 UTC (lowest traffic). B) Friday 18:00 UTC (team on call).",
            recommendation="A: roughly 200 active sessions affected instead of 2,000.",
            urgency="low",
            project_id=pid,
            tags=["ops"],
            created_at=ago(days=2, hours=5),
        ),
        LeaderBriefing(
            id=_uuid("briefing:ratelimit"),
            title="Start rate limiting in report-only mode?",
            description="Enforcing limits right away could reject traffic from existing integrations.",
            options="A) Enforce immediately. B) Report-only for a week, then enforce.",
            recommendation="B: measure real per-key peaks before rejecting anything.",
            urgency="medium",
            status="resolved",
            resolution="B. One week report-only, then enforce with the measured limits.",
            project_id=pid,
            tags=["api"],
            created_at=ago(days=4),
            resolved_at=ago(days=3, hours=20),
        ),
    ]

    all_agents = list(agents.values()) + metrics_member_agents + side.agents

    # -- Token usage (the usage_attribution tool) -------------------------------
    # Measured dispatches carry four-layer usage from their transcript (Claude) or
    # rollout (Codex). Three are left unmeasured on purpose: a sub-agent that never
    # wrote a transcript, a Codex member still starting, and the queued export.
    # Memo authorship leaves the agent->task edges the attribution chain follows.
    usage_rng = random.Random(4217)
    unmeasured = {"draco-docs", "Noether", f"wf-{_cc_id(WF_METRICS, 4)[:10]}"}
    for agent in all_agents:
        if agent.name in unmeasured:
            continue
        codex = agent.harness is HarnessId.CODEX
        scale = 6 if agent.role == "leader" else 1
        agent.input_tokens = usage_rng.randint(20_000, 160_000) * scale
        agent.output_tokens = usage_rng.randint(15_000, 120_000) * scale
        agent.cache_creation_tokens = 0 if codex else usage_rng.randint(60_000, 400_000) * scale
        agent.cache_read_tokens = usage_rng.randint(900_000, 9_000_000) * scale
        agent.tokens_source = TokenSource.CODEX_ROLLOUT if codex else TokenSource.TRANSCRIPT
        agent.tokens_measured_at = agent.last_active_at
        if not codex and agent.role != "leader":
            agent.transcript_path = str(
                session_probe.project_transcripts(root_path) / (agent.session_id or "")
                / "subagents" / f"agent-{agent.cc_tool_use_id or agent.id[:17]}.jsonl"
            )
    by_name = {agent.name: agent for agent in all_agents}
    worked_on = sorted({
        (by_name[memo.author].id, memo.author, memo.task_id)
        for memo in memos if memo.author in by_name and by_name[memo.author].role != "leader"
    })
    links = [
        KnowledgeLinkModel(
            from_kind=AGENT_TASK_LINK_FROM_KIND, from_id=agent_id,
            to_kind=AGENT_TASK_LINK_TO_KIND, to_id=task_id,
            link_type=AGENT_TASK_LINK_TYPE, context=f"author={author} via=task_memo_add",
            link_source=AGENT_TASK_LINK_SOURCE, project_id=pid, created_at=ago(hours=1),
        )
        for agent_id, author, task_id in worked_on
    ]

    return {
        "projects": [ProjectModel.from_pydantic(p) for p in (project, *side.projects)],
        "teams": [TeamModel.from_pydantic(t) for t in (*all_teams, *side.teams)],
        "agents": [AgentModel.from_pydantic(a) for a in all_agents],
        "tasks": [TaskModel.from_pydantic(t) for t in tasks.values()],
        "task_memos": [TaskMemoModel.from_pydantic(m) for m in memos],
        "reports": [ReportModel.from_pydantic(r) for r in reports],
        "leader_briefings": [LeaderBriefingModel.from_pydantic(b) for b in briefings],
        "meetings": [MeetingModel.from_pydantic(meeting)],
        "meeting_messages": [MeetingMessageModel.from_pydantic(m) for m in meeting_msgs],
        "agent_activities": [AgentActivityModel.from_pydantic(a) for a in activities],
        "events": [EventModel.from_pydantic(e) for e in events],
        "workflow_runs": [WorkflowRunModel.from_pydantic(r) for r in workflow_runs],
        "workflow_agents": [WorkflowAgentModel.from_pydantic(a) for a in workflow_agents],
        "knowledge_links": links,
        "ecosystem_repo_profiles": [EcosystemRepoProfileModel.from_pydantic(p) for p in eco_profiles],
    }


# ---------------------------------------------------------------------------
# A year of usage: the past sessions of every project and what each session used.
# ---------------------------------------------------------------------------


class UsagePattern(NamedTuple):
    """How a project was used: phases ``(from, to, chance)`` in days before today, each with
    the chance of a session on a working day; the share of its sessions run in Codex; how
    heavy its sessions were; and the titles its Codex threads got."""

    phases: tuple[tuple[int, int, float], ...]
    codex_share: float
    weight: float
    titles: tuple[str, ...]


USAGE_PATTERNS: dict[str, UsagePattern] = {
    DOCS: UsagePattern(((360, 121, 0.12), (120, 75, 0.45), (74, 9, 0.12)), 0.15, 0.5, (
        "Proofread the API reference", "Draft the webhooks guide", "Fix broken links", "Write the quick start")),
    PIPELINE: UsagePattern(((330, 150, 0.55), (149, 2, 0.15)), 0.3, 1.0, (
        "Speed up the nightly load", "Fix late-arriving events", "Add a freshness check", "Backfill missing sessions")),
    MOBILE: UsagePattern(((220, 1, 0.45),), 0.6, 0.8, (
        "Investigate the crash on resume", "Profile app start-up", "Add pull to refresh",
        "Polish the settings screen")),
    AURORA: UsagePattern(((44, 1, 0.7),), 0.25, 1.3, (
        "Tune the rate limiter", "Fix flaky checkout tests", "Review the session store migration",
        "Speed up dashboard queries")),
}


class ClaudeQuarter(NamedTuple):
    """The like requests a Claude Code session made in one quarter hour: model, count, one request's layers."""

    at: datetime
    model: str
    requests: int
    layers: tuple[int, int, int, int]  # TOKEN_LAYERS order


@dataclass(frozen=True)
class DemoSession:
    """One session and what it used: Claude Code by quarter hour, Codex reply by reply."""

    session_id: str  # the Claude Code session, or the Codex root thread
    project: str
    harness: HarnessId
    title: str
    opened: datetime
    closed: datetime
    claude: tuple[ClaudeQuarter, ...] = ()
    codex: tuple[tuple[datetime, PricingRequestLine], ...] = ()

    def layers(self) -> tuple[int, int, int, int]:
        """The four layers summed, as the session's leader row carries them."""
        if self.harness is HarnessId.CODEX:
            return (sum(r.input_tokens - r.cached_input_tokens for _, r in self.codex),
                    sum(r.output_tokens for _, r in self.codex), 0,
                    sum(r.cached_input_tokens for _, r in self.codex))
        return tuple(sum(q.layers[i] * q.requests for q in self.claude) for i in range(4))  # type: ignore[return-value]


def _draw(session_id: str, project: str, harness: HarnessId, title: str,
          opened: datetime, closed: datetime) -> DemoSession:
    """A session's requests, quarter hour by quarter hour, from a generator seeded by its id."""
    rng = random.Random(session_id)
    weight = USAGE_PATTERNS[project].weight
    claude: list[ClaudeQuarter] = []
    codex: list[tuple[datetime, PricingRequestLine]] = []
    epoch = bucket_of(opened)
    while epoch < closed.timestamp():
        start, end = max(opened, from_timestamp(epoch)), min(closed, from_timestamp(epoch + USAGE_BUCKET_SECONDS))
        epoch += USAGE_BUCKET_SECONDS
        if rng.random() < 0.15:  # a quarter spent reading, or away
            continue
        if harness is HarnessId.CLAUDE_CODE:
            model = rng.choices((CLAUDE_MAIN, CLAUDE_HELPER, CLAUDE_LIGHT), (72, 20, 8))[0]
            layers = (rng.randint(300, 4_000), rng.randint(300, 3_500), rng.randint(800, 9_000),
                      rng.randint(30_000, 150_000))
            claude.append(ClaudeQuarter(start, model, max(1, round(rng.randint(8, 30) * weight)), layers))
            continue
        for _ in range(max(1, round(rng.randint(1, 4) * weight))):
            input_tokens = rng.randint(40_000, 180_000)
            codex.append((start + (end - start) * rng.random(), PricingRequestLine(
                request_id=_uuid(f"request:{session_id}:{len(codex)}"),
                model=CODEX_MAIN if rng.random() < 0.7 else CODEX_CODE,
                service_tier="default",
                input_tokens=input_tokens,
                cached_input_tokens=int(input_tokens * rng.uniform(0.75, 0.92)),
                output_tokens=rng.randint(900, 7_000),
            )))
    codex.sort(key=lambda item: item[0])
    return DemoSession(session_id, project, harness, title, opened, closed, tuple(claude), tuple(codex))


def past_sessions() -> list[DemoSession]:
    """The finished sessions of the last year, by USAGE_PATTERNS: a project has one on a day or none."""
    rng = random.Random(20261219)
    today = NOW.astimezone().date()
    sessions = []
    for days in range(366, 0, -1):
        day = today - timedelta(days=days)
        midnight = datetime(day.year, day.month, day.day).astimezone()  # local
        for project, pattern in USAGE_PATTERNS.items():
            chance = next((c for first, last, c in pattern.phases if first >= days >= last), 0.0)
            if rng.random() >= chance * (0.25 if day.weekday() >= 5 else 1):
                continue
            opened = midnight + timedelta(hours=rng.uniform(8.5, 16.5))
            closed = opened + timedelta(hours=rng.uniform(0.8, 5))
            harness = HarnessId.CODEX if rng.random() < pattern.codex_share else HarnessId.CLAUDE_CODE
            sessions.append(_draw(_uuid(f"session:{project}:{days}"), project, harness,
                                  rng.choice(pattern.titles), opened, closed))
    return sessions


def live_sessions() -> list[DemoSession]:
    """What the sessions at work now have used since they opened."""
    return [_draw(session_id, live.project, live.harness, live.title, _opened(session_id), ago(minutes=1))
            for session_id, live in LIVE_SESSIONS.items()]


def history_rows(sessions: list[DemoSession], projects: dict[str, str]) -> tuple[list[TeamModel], list[AgentModel]]:
    """Each past session's container team and leader as the hooks leave them: finished, with what it used."""
    teams, leaders = [], []
    for session in sessions:
        codex = session.harness is HarnessId.CODEX
        team = Team(
            # The Codex adapter names the team after the whole root thread, Claude Code after 8 characters.
            name=f"session-{session.session_id if codex else session.session_id[:8]}",
            mode=OrchestrationMode.COORDINATE, project_id=projects[session.project], status=TeamStatus.COMPLETED,
            config={"kind": "session", "owner_session_id": session.session_id},
            created_at=session.opened, updated_at=session.closed, completed_at=session.closed,
        )
        input_tokens, output_tokens, cache_creation, cache_read = session.layers()
        leader = Agent(
            team_id=team.id, name="Codex Leader" if codex else "Leader", role="leader",
            status=AgentStatus.OFFLINE, model=CODEX_MAIN if codex else CLAUDE_MAIN,
            project_id=projects[session.project], source="hook", harness=session.harness,
            session_id=session.session_id, cc_tool_use_id=session.session_id if codex else None,
            created_at=session.opened, last_active_at=session.closed,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_creation_tokens=cache_creation, cache_read_tokens=cache_read,
            tokens_source=TokenSource.CODEX_ROLLOUT if codex else TokenSource.TRANSCRIPT,
            tokens_measured_at=session.closed,
        )
        team.leader_agent_id = leader.id
        teams.append(TeamModel.from_pydantic(team))
        leaders.append(AgentModel.from_pydantic(leader))
    return teams, leaders


async def seed_usage(
    db_url: str, sessions: list[DemoSession], sources: dict[str, str], roots: dict[str, str], codex_home: Path,
) -> int:
    """Put what the sessions used into the usage ledger the way each host's usage gets there.

    Claude Code: the priced rows a transcript parse leaves, one a quarter hour, written onto
    the session's leader row (``sources``: session id -> agents row) by the ledger's writer.
    Codex: each session's log and its thread in the state database under ``codex_home``,
    read, priced and projected by the API's own recorder. Either way the rows carry the
    project of the agents row behind them. Returns the number of ledger rows.
    """
    store = UsageBucketStore(db_url)
    prices = TariffHistory([])  # the bundled rates, as on a machine that never downloaded any
    for session in sessions:
        if session.claude:
            buckets, pricing = as_claude_buckets(_claude_rows(session.claude, prices))
            await store.write_agent(sources[session.session_id], harness=HarnessId.CLAUDE_CODE,
                                    buckets=buckets, pricing=pricing)
    _write_codex_home(codex_home, [session for session in sessions if session.codex], roots)
    await _record_codex(db_url, codex_home)
    async with get_session(db_url) as session:
        return int(await session.scalar(select(func.count()).select_from(UsageTimeBucketModel)) or 0)


def _claude_rows(quarters: Iterable[ClaudeQuarter], prices: TariffHistory) -> list[PricedBucketRow]:
    """The rows a parse of the transcript tallies: each quarter's requests, priced one by one."""
    rows: list[PricedBucketRow] = []
    for quarter in quarters:
        key = (bucket_of(quarter.at), quarter.model, "standard")
        # Cache writes are five-minute ones.
        each = prices.amount(quarter.at.timestamp(), key, quarter.layers, "standard", quarter.layers[2], 0)
        n = quarter.requests
        rows.append((*key, *(layer * n for layer in quarter.layers), n,
                     None if each is None else each * n, 0 if each is None else n))
    return rows


# Codex's own threads table (state_5.sqlite): the columns a title is read from
# (aiteam.api._codex_state.thread_names) and the ones Codex requires, as Codex declares them.
CODEX_THREADS_TABLE = """CREATE TABLE threads (
    id TEXT PRIMARY KEY,
    rollout_path TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    model_provider TEXT NOT NULL,
    cwd TEXT NOT NULL,
    title TEXT NOT NULL,
    sandbox_policy TEXT NOT NULL,
    approval_mode TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    thread_source TEXT,
    name TEXT
)"""


def _write_codex_home(home: Path, sessions: list[DemoSession], roots: dict[str, str]) -> None:
    """Each Codex session's log, and its thread in the state database the titles are read from.

    Replaces what an earlier build left in this home, so that its logs are not read twice.
    """
    shutil.rmtree(home / "sessions", ignore_errors=True)
    state = codex_state_db_path(home)
    state.unlink(missing_ok=True)
    state.parent.mkdir(parents=True, exist_ok=True)
    threads = []
    for session in sessions:
        local = session.opened.astimezone()
        name = f"rollout-{local:%Y-%m-%dT%H-%M-%S}-{session.session_id}.jsonl"
        path = home / "sessions" / f"{local:%Y/%m/%d}" / name
        _write_rollout(path, session, roots[session.project])
        threads.append((
            session.session_id, str(path), int(session.opened.timestamp()), int(session.closed.timestamp()),
            "cli", "openai", roots[session.project], session.title, '{"type":"workspace-write"}', "on-request",
            0, CODEX_MAIN, "user", session.title,
        ))
    with closing(sqlite3.connect(state)) as db, db:
        db.execute(CODEX_THREADS_TABLE)
        db.executemany(f"INSERT INTO threads VALUES ({', '.join('?' * 14)})", threads)


def _write_rollout(path: Path, session: DemoSession, cwd: str) -> None:
    """One session log: each reply's usage and the quota windows it was served under."""
    def line(at: datetime, kind: str, payload: dict) -> str:
        return json.dumps({"timestamp": at.isoformat(), "type": kind, "payload": payload}) + "\n"

    lines = [line(session.opened, "session_meta",
                  {"id": session.session_id, "cwd": cwd, "model_provider": "openai"})]
    for at, request in session.codex:
        usage = {"input_tokens": request.input_tokens, "cached_input_tokens": request.cached_input_tokens,
                 "cache_write_input_tokens": 0, "output_tokens": request.output_tokens}
        lines += [
            line(at, "token_usage_record", {
                "response_id": request.request_id, "thread_id": session.session_id, "model": request.model,
                "service_tier": request.service_tier, "usage": usage}),
            line(at, "event_msg", {"type": "token_count", "info": {"last_token_usage": usage}, "rate_limits": {
                "limit_id": "codex",
                "primary": {"window_minutes": PLAN_5H_MS // 60_000,
                            "resets_at": int(_window_end(at, FIVE_HOUR_START, PLAN_5H_MS).timestamp())},
                "secondary": {"window_minutes": PLAN_WEEK_MS // 60_000,
                              "resets_at": int(_window_end(at, WEEK_START, PLAN_WEEK_MS).timestamp())}}}),
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")


async def _record_codex(db_url: str, codex_home: Path) -> None:
    """Read the Codex home as the API does: journal, price and project into the ledger until all is in."""
    recorder = CodexUsageRecorder(CodexUsageJournalRepository(db_url), codex_home=codex_home,
                                  max_scan_seconds=30, buckets=UsageBucketStore(db_url))
    try:
        while True:
            result = await recorder.run_once()
            if not (result["observations_seen"] or result.get("responses_priced")
                    or result.get("bucket_facts_projected")):
                break
    finally:
        await recorder.stop()


# Insertion order is FK-safe: parents before children.
_INSERT_ORDER = (
    "projects", "teams", "agents", "tasks", "task_memos", "reports",
    "leader_briefings", "meetings", "meeting_messages", "agent_activities", "events",
    "workflow_runs", "workflow_agents", "knowledge_links", "ecosystem_repo_profiles",
)


async def seed(db_url: str, root_path: str) -> dict[str, int]:
    """Create the schema and insert the full demo dataset and its year of usage. Returns row counts."""
    await init_db(db_url)
    dataset = build_dataset(root_path)
    projects = {row.name: row for row in dataset["projects"]}
    past = past_sessions()
    teams, leaders = history_rows(past, {name: row.id for name, row in projects.items()})
    dataset["teams"] += teams
    dataset["agents"] += leaders
    counts: dict[str, int] = {}
    async with get_session(db_url) as session:
        for label in _INSERT_ORDER:
            rows = dataset[label]
            session.add_all(rows)
            counts[label] = len(rows)
    counts["notices"] = await seed_notices(db_url)
    sessions = past + live_sessions()
    sources = {row.session_id: row.id for row in dataset["agents"] if row.role == "leader"}
    roots = {name: row.root_path for name, row in projects.items()}
    counts["usage_time_buckets"] = await seed_usage(db_url, sessions, sources, roots, demo_session_home(root_path))
    counts["plan_quota_snapshots"] = await seed_plan_account(
        db_url, [request for session in sessions for request in session.codex])
    return counts


async def _project_id(repo: StorageRepository, name: str) -> str:
    return next(project.id for project in await repo.list_projects() if project.name == name)


async def seed_notices(db_url: str) -> int:
    """Queued notices and recent blocks, written through the notice ledger itself.

    The ledger validates every key, variant and parameter against the catalog, so
    a notice the product could never show is refused here too. The decisions
    notice is built the way its detector builds it, from the pending briefings.
    """
    from aiteam.services.notices.detectors.channels import MENTION, MentionInbox, legacy_mention_reader
    from aiteam.services.notices.detectors.decisions import pending_decisions

    repo = StorageRepository(db_url)
    pid = await _project_id(repo, AURORA)
    session = LEADER_SESSIONS["atlas-lead"]

    waiting = await pending_decisions(repo, pid, NOW)
    ids = ",".join(sorted(item.id for item in waiting))
    decisions_key = f"decisions_pending:{hashlib.sha256(f'{pid}|{ids}'.encode()).hexdigest()[:8]}"
    # (key, catalog_id, params, project, host, source, first_seen, last_seen,
    #  terminal event it was last shown on, when) - None: never pushed to a terminal.
    # The two mentions cross hosts: a Codex member pings the Claude leader and a
    # Claude member pings the Codex leader, each shown to its own host's session.
    cc_mention, codex_mention = ago(minutes=9), ago(minutes=31)
    cc_key = MentionInbox(legacy_mention_reader("cc")).prefix(pid) + cc_mention.isoformat()
    codex_key = MentionInbox(legacy_mention_reader("codex")).prefix(pid) + codex_mention.isoformat()
    queued = [
        (decisions_key, "decisions_pending", {"n": len(waiting), "title": waiting[0].title},
         pid, "", "decisions", waiting[0].created_at, ago(minutes=6), "UserPromptSubmit", ago(minutes=6)),
        (cc_key, MENTION,
         {"sender": "Hypatia", "channel": "team:Platform Core", "n": 2,
          "details": "Hypatia in team:Platform Core: error bodies now follow problem+json; "
                     "the rate limiter should return the same shape for 429."},
         pid, "cc", "channels", cc_mention, cc_mention, "UserPromptSubmit", ago(minutes=8)),
        (codex_key, MENTION,
         {"sender": "orion-backend", "channel": "team:Platform Core", "n": 1,
          "details": "orion-backend in team:Platform Core: 429 responses carry a Retry-After "
                     "header; please keep it when you wrap the body."},
         pid, "codex", "channels", codex_mention, codex_mention, "UserPromptSubmit", ago(minutes=30)),
        (f"codex_untrusted:{_uuid('trust')[:8]}", "codex_untrusted", {},
         "", "codex", "codex_trust", ago(hours=5), ago(hours=1), None, None),
    ]
    for key, catalog_id, params, project_id, host, source, first, last, event, shown in queued:
        for at in (first, last):  # the second hit refreshes last_seen, as a detector does
            await ledger.register(
                repo, key=key, catalog_id=catalog_id, params=params, project_id=project_id,
                host=host, source=source, now=at,
            )
        if event is not None:
            await repo.insert_notice_delivery_if_absent(NoticeDelivery(
                id=_uuid(f"delivery:{key}"), key=key, host=host or "cc",
                session_id=CODEX_ROOT if host == "codex" else session,
                event=event, language="en", claimed_at=shown, emitted_at=shown, confirmed_at=shown,
            ))
    # The user put the Codex trust review off for a day (the Dashboard's snooze).
    snoozed_at = ago(minutes=50)
    await repo.set_notice_status(
        queued[-1][0], NoticeStatus.SNOOZED, snoozed_at, snoozed_until=snoozed_at + timedelta(hours=24),
    )

    # Blocks and branch switches are rendered by the hook on the spot and reach the
    # ledger as local records; import them the way the next exit hook would.
    checkout = hashlib.sha256(b"aurora-demo:checkout").hexdigest()[:8]
    blocks = [
        ("blocked_secret_add", f"blocked_secret_add:{session}:1", "", {"file": ".env.production"},
         "PreToolUse", ago(hours=5)),
        ("branch_switched", f"branch_switched:{checkout}:master:fix/session-cache", "",
         {"repo": "aurora-web", "ob": "master", "nb": "fix/session-cache"}, "UserPromptSubmit", ago(hours=2)),
        ("blocked_teardown", f"blocked_teardown:{session}:2", "unsaved",
         {"target": "aurora-worktrees/feature-auth-flow"}, "PreToolUse", ago(days=1, hours=1)),
        ("blocked_foreign_branch", f"blocked_foreign_branch:{session}:3", "",
         {"branch": "feature/auth-flow"}, "PreToolUse", ago(days=1, hours=4)),
    ]
    records = [
        {"uuid": _uuid(f"local:{key}"), "kind": "local_notice", "catalog_id": catalog_id, "key": key,
         "variant": variant, "params": params, "project_id": pid, "session_id": session,
         "source": "workflow_reminder.py", "event": event, "language": "en", "at": at.isoformat()}
        for catalog_id, key, variant, params, event, at in blocks
    ]
    await ledger.import_local_records(repo, "cc", records, NOW)
    written, _ = await repo.list_notices(statuses=None, limit=100)
    missing = {key for _, key, *_ in blocks} - {row.key for row in written}
    if missing:  # import skips invalid records silently; a demo must not
        raise ValueError(f"notice ledger refused demo records: {sorted(missing)}")
    return len(written)


def demo_session_home(root_path: str) -> Path:
    """The demo's Codex home: the Codex sessions' logs and the state database with their titles."""
    return Path(root_path).parent / "aurora-codex-home"


# The plan's quota windows: the week began 3 days 2 hours ago and the 5-hour window 3 hours
# ago; the earlier ones follow each other back from there.
WEEK_START = NOW - timedelta(days=3, hours=2)
FIVE_HOUR_START = NOW - timedelta(hours=3)


def _window_end(at: datetime, start: datetime, length_ms: int) -> datetime:
    """When the quota window holding ``at`` resets, for windows of ``length_ms`` back to back from ``start``."""
    length = timedelta(milliseconds=length_ms)
    return start + (math.floor((at - start) / length) + 1) * length


async def seed_plan_account(db_url: str, requests: list[tuple[datetime, PricingRequestLine]]) -> int:
    """Three days of Codex quota observations, from what the Codex sessions used in them.

    The 5-hour and weekly percentages are what the requests cost at the bundled catalog,
    out of PLAN_CAPACITY_*. The observations go through the repository; the requests are
    in the session logs (seed_usage), which an API started with that Codex home prices.
    """
    repo = AccountUsageRepository(db_url)
    await repo.init_db()
    monitors = MonitorRepository(db_url)
    await monitors.init_db()
    catalog = load_catalog()
    account_key = hashlib.sha256(b"aurora-demo:codex-account").hexdigest()
    week_resets = _window_end(NOW, WEEK_START, PLAN_WEEK_MS)
    five_hours = timedelta(milliseconds=PLAN_5H_MS)
    account = PricingAccount(account_key=account_key, label="Aurora team", created_at=WEEK_START)

    times = []
    t = WEEK_START
    while t < NOW - timedelta(minutes=2):
        times.append(t)
        t += timedelta(minutes=30)
    times.append(NOW - timedelta(minutes=1))

    requests = sorted((item for item in requests if item[0] > WEEK_START), key=lambda item: item[0])
    amounts: dict[str, Decimal] = {}
    for offset in range(0, len(requests), 1000):
        chunk = [request for _, request in requests[offset:offset + 1000]]
        for item in quote_requests(PricingQuoteRequest(requests=chunk), catalog).items:
            amounts[item.request_id] = Decimal(item.amount_usd)

    def used(start: datetime, at: datetime, capacity: Decimal) -> int:
        spent = sum((amounts[r.request_id] for when, r in requests if start < when <= at), Decimal(0))
        return min(100, int(spent * 100 / capacity))

    for index, at in enumerate(times):
        start_5h = _window_end(at, FIVE_HOUR_START, PLAN_5H_MS) - five_hours
        windows = [
            (PLAN_WEEK_MS, week_resets, used(WEEK_START, at, PLAN_CAPACITY_WEEK_USD)),
            (PLAN_5H_MS, start_5h + five_hours, used(start_5h, at, PLAN_CAPACITY_5H_USD)),
        ]
        shared = [
            dict(snapshot_id=_uuid(f"quota:{index}:{duration}"), account_key=account_key, limit_id="codex",
                 used_percent=percent, window_duration_ms=duration, resets_at=resets, observed_at=at)
            for duration, resets, percent in windows
        ]
        quotas = [PricingQuotaSnapshot(**values, source="codex_app_server") for values in shared]
        plans = [PlanUsageSnapshot(**values, activity_observed_at=None, activity_tokens=None, activity_scope=None)
                 for values in shared]
        if index < len(times) - 1:
            await repo.save_capture(account, quotas, plan_snapshots=plans)
            continue
        # The last capture goes through the source fence, like a manual capture:
        # it also turns monitoring on for the account with its default interval.
        claim = await monitors.claim_source("demo-seed", utc_now())
        if claim is None or await monitors.save_source_capture(
            claim, account, quotas, plan_snapshots=plans,
        ) is None:
            raise RuntimeError("could not save the final demo capture")
        await monitors.release_source(claim)
    return len(times) * 2


def _stored(moment: datetime) -> str:
    """A moment as storage keeps it: naive UTC text (UtcDateTime)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def refresh_live(db_path: Path) -> list[str]:
    """Put the sessions at work, the working agents, the running workflow and the transcripts back to "just now".

    Writes only the demo database at ``db_path`` (plain sqlite, the API may be
    running) and touches the fixture transcripts under the Claude Code config folder.
    """
    now = utc_now()

    def stamp(minutes: float) -> str:
        return _stored(now - timedelta(minutes=minutes))

    notes = []
    root_path = _demo_root(db_path)
    con = sqlite3.connect(db_path)
    try:
        with con:
            moved = _reopen_sessions(con, now)
            for (session_id, name), (status, minutes, cur) in LIVE_STATE.items():
                con.execute(
                    "UPDATE agents SET status = ?, last_active_at = ?, current_task = ? "
                    "WHERE session_id = ? AND name = ?",
                    (status.value, stamp(minutes), cur, session_id, name),
                )
            members = con.execute(
                "SELECT cc_agent_id, label, state FROM workflow_agents WHERE run_id = ?", (WF_METRICS,),
            ).fetchall()
            for cc_id, label, state in members:
                live = state in ("running", "progress")
                status = "busy" if live else "offline" if state == "done" else "waiting"
                con.execute(
                    "UPDATE agents SET status = ?, last_active_at = ?, current_task = ? WHERE cc_tool_use_id = ?",
                    (status, stamp(1 if state != "done" else 10), None if state == "done" else label, cc_id),
                )
                if live:
                    con.execute(
                        "UPDATE workflow_agents SET last_activity_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND cc_agent_id = ?",
                        (stamp(1), stamp(1), WF_METRICS, cc_id),
                    )
            con.execute(
                "UPDATE workflow_runs SET last_activity_at = ?, updated_at = ? WHERE wf_id = ?",
                (stamp(1), stamp(1), WF_METRICS),
            )
        notes.append(f"{len(LIVE_SESSIONS)} sessions opened again ({moved} rows moved), "
                     f"{len(LIVE_STATE) + len(members)} agents and run {WF_METRICS} set to now")
    finally:
        con.close()
    for sid in LEADER_SESSIONS.values():
        transcript = session_probe.main_transcript(root_path, sid)
        if transcript.exists():
            os.utime(transcript)
            notes.append(f"touched {transcript}")
    return notes


def _reopen_sessions(con: sqlite3.Connection, now: datetime) -> int:
    """Open each session of LIVE_SESSIONS again its minutes before ``now``; the number of rows moved.

    What the session brought in since it opened moves with it by the same time: its
    leader, its container team and the members it started. Agents it took on from
    earlier keep their own start.
    """
    moved = 0
    for session_id, live in LIVE_SESSIONS.items():
        (opened,) = con.execute(
            "SELECT min(created_at) FROM agents WHERE session_id = ? AND role = 'leader'", (session_id,),
        ).fetchone()
        if opened is None:
            continue
        shift = now - timedelta(minutes=live.opened_minutes) - datetime.fromisoformat(opened).replace(tzinfo=UTC)
        for table, owned in (("agents", "session_id = ?"),
                             ("teams", "json_extract(config, '$.owner_session_id') = ?")):
            rows = con.execute(f"SELECT id, created_at FROM {table} WHERE {owned} AND created_at >= ?",
                               (session_id, opened)).fetchall()
            for row_id, created in rows:
                later = datetime.fromisoformat(created).replace(tzinfo=UTC) + shift
                con.execute(f"UPDATE {table} SET created_at = ? WHERE id = ?", (_stored(later), row_id))
            moved += len(rows)
    return moved


# ---------------------------------------------------------------------------
# Optional filesystem fixture for the two LIVE-probe project-detail cards.
# ---------------------------------------------------------------------------

# The fixture's git runs no hooks and reads none of the account's ignore or attribute
# rules (git looks for those in default files even without any configuration).
_GIT_APART = ("-c", f"core.hooksPath={os.devnull}", "-c", f"core.excludesFile={os.devnull}",
              "-c", f"core.attributesFile={os.devnull}")
_DEMO_IDENTITY = {"GIT_AUTHOR_NAME": "Aurora Demo", "GIT_AUTHOR_EMAIL": "demo@aurora.local",
                  "GIT_COMMITTER_NAME": "Aurora Demo", "GIT_COMMITTER_EMAIL": "demo@aurora.local"}


def _git_env() -> dict[str, str]:
    """The environment for the fixture's git: without the system and global configuration
    (and so the account's trace targets, hooks and identity), without any inherited GIT_*
    variable (repository, index, identity, trace), and with the demo's own identity."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
            **_DEMO_IDENTITY}


def _git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a git command in *cwd* apart from the account's git (``_git_env``); raises on failure if ``check``."""
    return subprocess.run(["git", *_GIT_APART, *args], cwd=str(cwd), check=check,
                          capture_output=True, text=True, env=_git_env())


def build_fixture(root_path: str) -> list[str]:
    """Build the throwaway git repo (+2 worktrees) and the session transcripts.

    Returns a list of human-readable notes about what was created. Everything is
    machine-local and disposable; the portable DB does not depend on it.
    """
    return _build_worktrees(Path(root_path)) + write_transcripts(root_path)


def _worktrees_beside(root: Path) -> Path:
    """Where the fixture's worktrees go: a folder beside the project root."""
    return root.parent / "aurora-worktrees"


def _build_worktrees(root: Path) -> list[str]:
    """A git repo at the project root with an initial commit and two worktrees beside it.

    Run again over an earlier fixture it builds the same: the scaffold is committed when it
    differs from what is there, and each worktree is made anew on its branch.
    """
    notes: list[str] = []
    root.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "master"], root)
    (root / "README.md").write_text("# Aurora Web Platform (demo fixture)\n")
    _git(["add", "-A"], root)
    if _git(["diff", "--cached", "--quiet"], root, check=False).returncode:
        _git(["commit", "-q", "-m", "chore: initial demo scaffold"], root)

    wt_base = _worktrees_beside(root)
    wt_base.mkdir(parents=True, exist_ok=True)
    wt_specs = [
        ("feature/auth-flow", wt_base / "feature-auth-flow", True),   # dirty
        ("fix/session-cache", wt_base / "fix-session-cache", False),  # clean
    ]
    for branch, wt_path, make_dirty in wt_specs:
        if wt_path.exists():
            _git(["worktree", "remove", "--force", str(wt_path)], root)
        _git(["worktree", "add", "-q", "-B", branch, str(wt_path), "master"], root)
        if make_dirty:
            (wt_path / "WORKING.md").write_text("uncommitted work in progress\n")
        notes.append(f"worktree {branch} -> {wt_path}")
    return notes


def write_transcripts(root_path: str) -> list[str]:
    """The Claude leaders' main transcripts, where session_probe looks for them.

    They give the two leaders distinct context watermarks and their sessions' titles.
    """
    notes: list[str] = []
    for name, sid in LEADER_SESSIONS.items():
        ctx = LEADER_CTX_TOKENS[name]
        # Split the total across the four usage fields the D1 reader sums.
        usage = {
            "input_tokens": 12_000,
            "cache_creation_input_tokens": 18_000,
            "cache_read_input_tokens": ctx - 12_000 - 18_000 - 6_000,
            "output_tokens": 6_000,
        }
        lines = [
            {"type": "user", "message": {"role": "user", "content": "demo session bootstrap"}},
            {"type": "assistant", "message": {
                "role": "assistant",
                "model": f"{CLAUDE_MAIN}[1m]",
                "usage": usage,
            }},
            # The title Claude Code gives the session, which the session lists show.
            {"type": "ai-title", "aiTitle": LIVE_SESSIONS[sid].title, "sessionId": sid},
        ]
        fpath = session_probe.main_transcript(root_path, sid)
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        notes.append(f"transcript {name} ({round(ctx/10_000, 1)}% ctx) -> {fpath}")
    return notes


# ---------------------------------------------------------------------------
# Before anything is written: the demo stays in its sandbox and off the OS database.
# ---------------------------------------------------------------------------

_TRANSCRIPTS = "the session transcripts (CLAUDE_CONFIG_DIR, else HOME)"


def _demo_root(db_path: Path) -> str:
    """Aurora's root path in a demo database; exits for any other database."""
    with closing(sqlite3.connect(db_path)) as con:
        row = con.execute("SELECT root_path FROM projects WHERE name = ?", (AURORA,)).fetchone()
    if row is None:
        raise SystemExit(f"{db_path} is not a demo database (no {AURORA} project)")
    return row[0]


def _build_places(root_path: str, *, fixture: bool) -> dict[str, Path]:
    """Where a build writes besides --db, each named with what decides it."""
    home = demo_session_home(root_path)
    places = {
        "the demo Codex home (beside the project root)": home,
        "its state database (CODEX_SQLITE_HOME, or sqlite_home in its config.toml)": codex_state_db_path(home),
    }
    if fixture:
        root = Path(root_path)
        places["the project root (--root-path)"] = root
        places["the worktrees beside it"] = _worktrees_beside(root)
        places[_TRANSCRIPTS] = session_probe.project_transcripts(root_path)
    return places


def _account_home() -> Path:
    """The account's home folder, whatever HOME says: a demo run points HOME into its sandbox."""
    return Path(os.path.expanduser(f"~{getpass.getuser()}"))


def _check_sandbox(target: Path, places: dict[str, Path]) -> None:
    """Exit before anything is written unless every place is inside the demo sandbox, the folder of --db.

    A folder holding the account's home would hold its Claude Code config and Codex home too.
    """
    sandbox = target.parent.resolve()
    if _account_home().resolve().is_relative_to(sandbox):
        sys.exit(f"{sandbox} holds your home folder: put --db in a folder of its own for the demo.")
    outside = [f"  {what}: {path}" for what, path in places.items() if sandbox not in path.resolve().parents]
    if outside:
        sys.exit(
            f"Refusing to write outside the demo sandbox {sandbox} (the folder of --db):\n" + "\n".join(outside)
            + "\nSet HOME and CLAUDE_CONFIG_DIR to folders inside it, leave CODEX_SQLITE_HOME unset, "
            "and keep --root-path inside it."
        )


def _refuse_os_database(target: Path) -> None:
    """Exit if --db is a database the OS uses here, through a link or not, even with --force.

    That is the database in effect (AITEAM_DB_PATH, else the data folder's) and the data
    folder's own, both as aiteam.paths resolves them.
    """
    for locate in (default_db_path, lambda: os_data_dir() / DB_NAME):
        try:
            database = locate()
        except DataDirMissing:
            continue  # no data folder here, so no database of the OS to keep
        if same_database(target, database):
            sys.exit(f"Refusing to write {database}: it is the OS database here, even with --force. "
                     "Pick a throwaway folder such as /tmp/aiteam-demo/, and leave AITEAM_DB_PATH unset for the seed.")


def _replace_target(target: Path, force: bool) -> None:
    """Make way for the build at ``target``: an existing file goes only with --force."""
    if not target.exists():
        return
    if not force:
        sys.exit(
            f"Target already exists: {target}\n"
            "Pass --force to overwrite, or choose a different --db path."
        )
    target.unlink()


async def _seed_and_close(db_url: str, root_path: str) -> dict[str, int]:
    """seed(), with the database closed before the event loop ends."""
    try:
        return await seed(db_url, root_path)
    finally:
        await close_db()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Seed a neutral demo AI Team OS database.")
    parser.add_argument("--db", required=True, help="Target SQLite file to build.")
    parser.add_argument(
        "--force", action="store_true", help="Overwrite the target file if it exists."
    )
    parser.add_argument(
        "--fixture", action="store_true",
        help="Also build the git + transcript fixture for the live-probe project-detail cards.",
    )
    parser.add_argument(
        "--root-path", default="",
        help="Project root_path (defaults to <db-parent>/aurora-web-src).",
    )
    parser.add_argument(
        "--refresh-live", action="store_true",
        help="Do not build: set the working agents, running workflow and transcripts to now.",
    )
    args = parser.parse_args(argv)
    target = Path(args.db).expanduser()
    _refuse_os_database(target)
    target = target.resolve()

    if args.refresh_live:
        if not target.exists():
            sys.exit(f"--refresh-live needs an existing demo database, not {target}")
        _check_sandbox(target, {_TRANSCRIPTS: session_probe.project_transcripts(_demo_root(target))})
        for note in refresh_live(target):
            print(note)
        return

    root_path = args.root_path or str(target.parent / "aurora-web-src")
    _check_sandbox(target, _build_places(root_path, fixture=args.fixture))
    _replace_target(target, args.force)

    db_url = f"sqlite+aiosqlite:///{target}"
    counts = asyncio.run(_seed_and_close(db_url, root_path))

    print(f"Seeded demo database at {target}")
    print(f"  project root_path: {root_path}")
    print(f"  plan usage log:    CODEX_HOME={demo_session_home(root_path)}")
    for label, n in counts.items():
        print(f"  {label:24s} {n}")
    print(f"  {'TOTAL rows':24s} {sum(counts.values())}")

    if args.fixture:
        print("\nBuilding live-probe fixture (git worktrees + session transcripts)...")
        try:
            notes = build_fixture(root_path)
        except subprocess.CalledProcessError as exc:
            sys.exit(f"Fixture build failed (the database is built, the fixture is not): {exc}\n{exc.stderr}")
        for note in notes:
            print(f"  {note}")
        print("Fixture ready - project-detail Leader/Worktree cards will render "
              "while the transcripts are fresh (<15min).")
    else:
        print("\n(No --fixture: Leader/Worktree project-detail cards are live probes "
              "and will be empty. Re-run with --fixture to populate them locally.)")


if __name__ == "__main__":
    main()
