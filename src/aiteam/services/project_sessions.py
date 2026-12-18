"""Read-only project session history and explicit running-task attribution.

Transcript freshness is activity evidence, never proof of a busy or ended host.
Container completion and automatic offline transitions retain session identity.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from aiteam.api import codex_turn, session_probe, session_registry, session_titles
from aiteam.clock import ensure_utc, from_timestamp
from aiteam.storage.partition import is_own
from aiteam.storage.repository import StorageRepository
from aiteam.types import Agent, HarnessId, TaskStatus, Team, ctx_tier_of

logger = logging.getLogger(__name__)

# History rows in one summary. Live sessions are always returned, even past this.
MAX_SUMMARY_SESSIONS = 20


def _codex_activity(leader: Agent, now: datetime) -> tuple[str, str] | None:
    """Refine a recent project observation with the selected native record."""
    if leader.harness != HarnessId.CODEX or not leader.transcript_path:
        return None
    lifecycle = codex_turn.record_lifecycle(Path(leader.transcript_path), leader.session_id, now)
    if lifecycle is None:
        return None
    state, timestamp = lifecycle
    # A terminal marker cannot override later activity from an independent hook.
    if leader.last_active_at and timestamp < ensure_utc(leader.last_active_at):
        return None
    return state, timestamp.isoformat()


def _time(value: datetime | None) -> str | None:
    return ensure_utc(value).isoformat() if value else None


def _fresh(value: str | None, now: datetime) -> bool:
    try:
        timestamp = ensure_utc(datetime.fromisoformat(value)) if value else None
        return bool(timestamp and timedelta(0) <= now - timestamp < session_probe.LIVE_WINDOW)
    except (TypeError, ValueError):
        return False


def _transcripts(root_path: str) -> tuple[dict[str, dict], bool]:
    """Only stat historical transcripts; content/context reads stay in the live probe."""
    rows: dict[str, dict] = {}
    complete = True
    try:
        if root_path:
            directory = session_probe.project_transcripts(root_path)
            if directory.is_dir():
                for path in directory.glob("*.jsonl"):
                    try:
                        if path.is_file():
                            rows[path.stem] = {"last_active_at": _time(from_timestamp(path.stat().st_mtime))}
                    except OSError:
                        complete = False
    except Exception:  # noqa: BLE001 - history is an observation, not an availability gate
        logger.warning("Session transcripts of %s could not be listed", root_path, exc_info=True)
        complete = False
    return rows, complete


def _registered_sessions() -> tuple[dict[str, dict], bool]:
    registry: dict[str, dict] = {}
    try:
        # Prefer a living registry row if a resumed session appears in two pids.
        for record in session_registry.read_sessions():
            if not record.session_id:
                continue
            row = registry.setdefault(record.session_id, {})
            alive = session_registry.process_alive(record.pid)
            if row.get("cc_process_alive") is True:
                continue
            row.update(cc_pid=record.pid, cc_status=record.status or None, cc_process_alive=alive)
    except Exception:  # noqa: BLE001 - history is an observation, not an availability gate
        logger.warning("The session registry could not be read", exc_info=True)
        return registry, False
    return registry, True


def _empty(session_id: str) -> dict:
    return {
        "session_id": session_id, "name": f"Session-{session_id[:8]}", "title": None, "model": "",
        "harness": None, "status": "unknown", "activity_state": "unknown",
        "status_source": "identity_only", "current_task": "", "last_active_at": None,
        "started_at": None, "live": False, "ctx_tokens": None, "ctx_window": None,
        "ctx_pct": None, "in_flight_tasks": None, "in_flight_task_ids": [],
        "cc_pid": None, "cc_status": None, "cc_process_alive": None, "observation_at": None,
        "origin_node": "",
    }


def _elsewhere(origin: str) -> bool:
    """A session of another node (multi-host sync): its files and processes are on that machine."""
    return not is_own(origin)


def _latest_leaders(leaders: list[Agent]) -> dict[str, Agent]:
    """Each session's most recently active leader record."""
    latest: dict[str, Agent] = {}
    for leader in sorted(leaders, reverse=True, key=lambda leader: (
            _time(leader.last_active_at) or "", _time(leader.created_at), leader.id)):
        latest.setdefault(leader.session_id, leader)
    return latest


async def _add_titles(rows: list[dict], leaders: list[Agent], root_path: str) -> None:
    """Each row's title as its host shows it (aiteam.api.session_titles)."""
    leaders_of: dict[str, list[Agent]] = {}
    for leader in leaders:
        leaders_of.setdefault(leader.session_id, []).append(leader)
    titles = await session_titles.titles(session_titles.title_source(
        row["session_id"], row["harness"], leaders_of.get(row["session_id"], ()),
        root_path=root_path, origin_node=row["origin_node"]) for row in rows)
    for row in rows:
        row["title"] = titles.get(row["session_id"])


def _codex_observations(latest: dict[str, Agent], now: datetime) -> dict[str, tuple[str, str]]:
    """The native records of recently active Codex sessions. Call from a worker thread.

    The bounded tail read only refines a recent DB observation; old history
    keeps its DB status instead of costing a file read per request.
    """
    observations = {
        session_id: _codex_activity(leader, now) for session_id, leader in latest.items()
        if _fresh(_time(leader.last_active_at), now) and not _elsewhere(leader.origin_node)
    }
    return {session_id: observation for session_id, observation in observations.items() if observation}


def _session_rows(
    file_rows: dict[str, dict], registry: dict[str, dict], teams: list[Team], leaders: list[Agent],
    native: dict[str, tuple[str, str]], probes: list[dict], now: datetime,
) -> dict[str, dict]:
    """One row per session that any source knows, by session id."""
    rows = {session_id: _empty(session_id) for session_id in file_rows}
    for session_id, metadata in file_rows.items():
        rows[session_id].update(metadata, harness=HarnessId.CLAUDE_CODE.value,
                                status_source="activity_only")

    # A container's identity survives a missing/rebound Leader. Its lifecycle is
    # deliberately not projected as host-session status.
    for team in teams:
        owner = team.config.get("owner_session_id")
        if team.config.get("kind") != "session" or not isinstance(owner, str) or not owner.strip():
            continue
        row = rows.setdefault(owner, _empty(owner))
        row["origin_node"] = team.origin_node
        recorded = _time(team.created_at)
        if recorded and (not row["started_at"] or recorded < row["started_at"]):
            row["started_at"] = recorded

    for leader in leaders:
        row = rows.setdefault(leader.session_id, _empty(leader.session_id))
        recorded = _time(leader.created_at)
        if recorded and (not row["started_at"] or recorded < row["started_at"]):
            row["started_at"] = recorded
    for session_id, leader in _latest_leaders(leaders).items():
        row = rows[session_id]
        row.update(name=leader.name, model=leader.model or "",
                   harness=leader.harness.value if leader.harness is not None else row["harness"],
                   status=str(leader.status), current_task=leader.current_task or "",
                   status_source="remote_observation" if _elsewhere(leader.origin_node) else "db_observation",
                   origin_node=leader.origin_node)
        observed = _time(leader.last_active_at)
        if observed and (not row["last_active_at"] or observed > row["last_active_at"]):
            row["last_active_at"] = observed
        row["activity_state"] = (
            "busy" if leader.status == "busy" and _fresh(observed, now)
            else "idle" if leader.status == "waiting"
            else "offline" if leader.status == "offline" else "unknown"
        )

    for session_id, (state, observed_at) in native.items():
        row = rows[session_id]
        row.update(activity_state=state, status="busy" if state == "busy" else "waiting",
                   status_source="codex_rollout", observation_at=observed_at)
        if not row["last_active_at"] or observed_at > row["last_active_at"]:
            row["last_active_at"] = observed_at

    # Another node's session is shown as that node last reported it: this machine's
    # files, processes and registry say nothing about it (a copy of its transcript
    # synced here would read as live).
    elsewhere = {session_id for session_id, row in rows.items() if _elsewhere(row["origin_node"])}
    for probe in probes:
        session_id = probe["session_id"]
        if session_id in elsewhere:
            continue
        row = rows.setdefault(session_id, _empty(session_id))
        row.update(name=f"CEO-{probe['name']}", model=probe.get("model") or row["model"],
                   harness=HarnessId.CLAUDE_CODE.value)
        for field in ("ctx_tokens", "ctx_window", "ctx_pct", "cc_pid", "cc_process_alive"):
            if field in probe:
                row[field] = probe[field]
        if "cc_status" in probe:
            row["cc_status"] = probe["cc_status"] or None
        # A transcript mtime older than a DB observation must not move activity backwards.
        observed = probe.get("last_active_at")
        if observed and (not row["last_active_at"] or observed > row["last_active_at"]):
            row["last_active_at"] = observed

    for row in rows.values():
        if row["session_id"] not in elsewhere:
            row.update(registry.get(row["session_id"], {}))
        # Registry status is a host-reported activity observation. PID liveness
        # alone is not used: the existing probe cannot guard against PID reuse.
        if row.get("cc_status") in {"busy", "idle"} and row.get("cc_process_alive") is not False:
            row["activity_state"] = row["cc_status"]
            row["status"] = "busy" if row["cc_status"] == "busy" else "waiting"
            row["status_source"] = "cc_registry"
        fresh = _fresh(row["last_active_at"], now)
        if row["activity_state"] == "busy" and not fresh:
            row["activity_state"] = "unknown"
        row["live"] = row["activity_state"] == "busy" and fresh
        row["ctx_tier"] = ctx_tier_of(row["ctx_tokens"])
    return rows


def _is_current(row: dict) -> bool:
    """A session at work now: a project summary's ``leaders``."""
    return row["live"] and row["activity_state"] == "busy"


def _leaders_by_project(leaders: list[Agent]) -> dict[str, list[Agent]]:
    leaders_of: dict[str, list[Agent]] = {}
    for leader in leaders:
        if leader.project_id and leader.session_id and leader.session_id.strip():
            leaders_of.setdefault(leader.project_id, []).append(leader)
    return leaders_of


@dataclass(frozen=True)
class _RecentRows:
    """A project's session rows built from what can show recent work, and when its transcripts were last written."""

    rows: dict[str, dict]
    written: str | None


def _recent_rows(
    roots: dict[str, str], leaders_of: dict[str, list[Agent]], now: datetime,
) -> tuple[dict[str, _RecentRows], bool]:
    """Each project's ``_session_rows`` from transcript times, the registry, its ``leaders_of``
    and their Codex records; and whether every source was read. Call from a worker thread.

    No transcript of a Claude Code session is read, only when it was written.
    """
    registry, complete = _registered_sessions()
    found = {}
    for project_id, root_path in roots.items():
        file_rows, listed = _transcripts(root_path)
        complete = complete and listed
        own = leaders_of.get(project_id, [])
        rows = _session_rows(file_rows, registry, [], own, _codex_observations(_latest_leaders(own), now), [], now)
        found[project_id] = _RecentRows(
            rows=rows, written=max((row["last_active_at"] for row in file_rows.values()), default=None))
    return found, complete


@dataclass(frozen=True)
class ProjectActivity:
    """What ``project_sessions`` and the live probe conclude about a project, without its sessions."""

    live: bool  # a session is busy, or one's transcript was just written
    last_active_at: str | None


async def project_activity(
    roots: dict[str, str], leaders: list[Agent], now: datetime,
) -> dict[str, ProjectActivity]:
    """The activity of each project of ``roots`` (project id -> root path).

    ``leaders`` are those of any project active within LIVE_WINDOW: an earlier one cannot
    be live, and its last activity is the caller's to add.
    """
    found, _ = await asyncio.to_thread(_recent_rows, roots, _leaders_by_project(leaders), now)
    activity = {}
    for project_id, recent in found.items():
        just_written = (recent.written is not None
                        and now - datetime.fromisoformat(recent.written) < session_probe.LIVE_WINDOW)
        activity[project_id] = ProjectActivity(
            live=just_written or any(row["live"] for row in recent.rows.values()),
            last_active_at=max(filter(None, (row["last_active_at"] for row in recent.rows.values())), default=None),
        )
    return activity


async def live_sessions(
    repo: StorageRepository, roots: dict[str, str], now: datetime,
) -> tuple[dict[str, list[dict]], bool]:
    """The sessions at work in each project of ``roots`` (project id -> root path), titled,
    oldest first; and whether every source was read.

    The rows and the test are a project summary's (``leaders`` of ``project_sessions``),
    read from less: the leaders active within LIVE_WINDOW (an earlier one cannot be live),
    transcript times, the registry and Codex records. A session's start is its first
    leader's, among all its leaders.
    """
    leaders = await repo.find_agents_by_role("leader", active_since=now - session_probe.LIVE_WINDOW)
    leaders_of = _leaders_by_project(leaders)
    found, complete = await asyncio.to_thread(_recent_rows, roots, leaders_of, now)
    current = {project_id: [row for row in recent.rows.values() if _is_current(row)]
               for project_id, recent in found.items()}
    session_ids = [row["session_id"] for rows in current.values() for row in rows]
    first_seen: dict[str, str] = {}
    for leader in await repo.find_agents_by_role("leader", session_ids=session_ids) if session_ids else ():
        recorded = _time(leader.created_at)
        if recorded and (leader.session_id not in first_seen or recorded < first_seen[leader.session_id]):
            first_seen[leader.session_id] = recorded
    live: dict[str, list[dict]] = {}
    for project_id, rows in current.items():
        if not rows:
            continue
        for row in rows:
            row["started_at"] = min(filter(None, (row["started_at"], first_seen.get(row["session_id"]))),
                                    default=None)
        rows.sort(key=lambda row: (row["started_at"] or "", row["session_id"]))
        await _add_titles(rows, leaders_of.get(project_id, []), roots[project_id])
        live[project_id] = rows
    return live, complete


async def project_sessions(
    repo: StorageRepository, project_id: str, root_path: str,
    teams: list[Team], probes: list[dict], now: datetime,
) -> dict:
    (file_rows, listed), (registry, registered) = await asyncio.to_thread(
        lambda: (_transcripts(root_path), _registered_sessions()))
    complete = listed and registered
    try:
        leaders = [leader for leader in await repo.find_agents_by_role("leader", project_id=project_id)
                   if leader.session_id and leader.session_id.strip()]
    except Exception:  # noqa: BLE001
        logger.warning("The leaders of project %s could not be read", project_id, exc_info=True)
        leaders = []
        complete = False
    native = await asyncio.to_thread(_codex_observations, _latest_leaders(leaders), now)
    rows = _session_rows(file_rows, registry, teams, leaders, native, probes, now)

    # Only exact persisted identifiers carry attribution. A display label in
    # assigned_to and historical worked_on links cannot prove a current executor.
    team_by_id = {team.id: team for team in teams}
    try:
        running = await repo.list_tasks_by_project(project_id, status=TaskStatus.RUNNING)
        assigned_agents: dict[str, Agent | None] = {}
        unattributed = 0
        task_ids: dict[str, set[str]] = {session_id: set() for session_id in rows}
        for task in running:
            owner = None
            if task.assigned_to:
                if task.assigned_to not in assigned_agents:
                    assigned_agents[task.assigned_to] = await repo.get_agent(task.assigned_to)
                agent = assigned_agents[task.assigned_to]
                agent_team = team_by_id.get(agent.team_id) if agent else None
                if agent and (agent.project_id == project_id or (not agent.project_id and agent_team)):
                    owner = agent.session_id
            else:
                team = team_by_id.get(task.team_id)
                owner = team.config.get("owner_session_id") if team else None
            if owner in task_ids:
                task_ids[owner].add(task.id)
            else:
                unattributed += 1
        for session_id, row in rows.items():
            row["in_flight_task_ids"] = sorted(task_ids[session_id])
            row["in_flight_tasks"] = len(task_ids[session_id])
    except Exception:  # noqa: BLE001 - failed measurements must remain unknown
        unattributed = None

    ordered = sorted(rows.values(), key=lambda row: (row["last_active_at"] or "", row["session_id"]),
                     reverse=True)
    # Current cards and counts come from the full history, never from the capped page.
    current = [row for row in ordered if _is_current(row)]
    kept = {row["session_id"] for row in current}
    history = [row for row in ordered if row["session_id"] not in kept]
    kept.update(row["session_id"] for row in history[:max(0, MAX_SUMMARY_SESSIONS - len(kept))])
    sessions = [row for row in ordered if row["session_id"] in kept]
    await _add_titles(sessions, leaders, root_path)
    return {"sessions": sessions, "sessions_complete": complete, "session_count": len(ordered),
            "sessions_truncated": len(sessions) < len(ordered),
            "leaders": current, "leader": current[0] if current else None,
            "last_activity_at": ordered[0]["last_active_at"] if ordered else None,
            "unattributed_running_tasks": unattributed}
