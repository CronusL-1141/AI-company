"""Whether a project's main sessions are there right now: one judgement for every caller.

The channel roster, the declared-name rule (only an absent holder's name passes on),
the mention receipt and, later, mention addressing all ask this module. Three states
(aiteam.types.ChannelPresence):

* Claude Code, in order:
  1. a live record of the session in a registry folder read now (the process is
     alive and started no later than the record, so a reused pid fails; an
     interactive session, not an SDK run) -> present. Folders read: the ones the
     sessions reported (aiteam.api.cc_config_scope, which keeps them across API
     restarts), the API's own and the request's;
  2. the session's folder is known and was read whole (every record parsed: Claude
     Code rewrites a record when the session changes state, and a read mid-write is
     no evidence of absence) -> absent;
  3. no activity for 12 hours -> absent;
  4. otherwise unknown: a session whose folder the API was never told, or whose
     registry was caught mid-write, can be there or not.
* Codex: a unique open window owns its thread. Idle time and unanswered
  messages do not close windows. Incomplete scans cannot release names.

Registry files are read on a worker thread; nothing here writes.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from aiteam.api import cc_config_scope, codex_views, codex_windows, session_registry
from aiteam.clock import ensure_utc, utc_now
from aiteam.paths import cc_config_dir, own_cc_config_dir
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import CODEX_SILENCE_SECONDS as CODEX_SILENCE_SECONDS
from aiteam.types import ChannelPresence, ChannelSessionIdentity, HarnessId

logger = logging.getLogger(__name__)

PRESENCE_WINDOW = timedelta(hours=12)
# The registry's start time is written by the process itself, just after the OS
# started it; this much earlier still counts as the same process.
_START_TOLERANCE_S = 1.0
_SDK_ENTRYPOINT = "sdk-cli"


@dataclass(frozen=True)
class _Registry:
    """Live records by session id, the folder each was found in, and the folders read whole."""

    live: Mapping[str, session_registry.SessionRecord] = field(default_factory=dict)
    found_in: Mapping[str, Path] = field(default_factory=dict)
    whole: frozenset[Path] = frozenset()


@dataclass(frozen=True)
class Presence:
    """What the registries, the sessions' folders and the Leader rows said at one moment."""

    now: datetime
    registry: _Registry = field(default_factory=_Registry)
    # The config folder of each Claude Code session that reported one.
    folders: Mapping[str, Path] = field(default_factory=dict)
    windows: codex_windows.WindowSnapshot = field(default_factory=lambda: codex_windows.WindowSnapshot({}, False))
    unconfirmed: frozenset[str] = frozenset()
    cc_active: Mapping[str, datetime] = field(default_factory=dict)
    # A project switch does not close a window. Capture before project filtering.
    open_window_ids: frozenset[str] = frozenset()

    def possible_codex_threads(self) -> frozenset[str] | None:
        """An incomplete scan cannot establish a closed window."""
        if not self.windows.complete:
            return None
        displays = {view.thread_id for view in self.windows.windows if view.thread_id}
        return self.unconfirmed.union(displays, self.windows.targets)

    def state(self, identity: ChannelSessionIdentity) -> ChannelPresence:
        sid = identity.session_id
        if identity.harness == HarnessId.CODEX:
            if sid in self.unconfirmed:
                return ChannelPresence.UNKNOWN
            return codex_state(self.windows, sid)
        if sid in self.registry.live:
            return ChannelPresence.PRESENT
        if self.folders.get(sid) in self.registry.whole:
            return ChannelPresence.ABSENT
        if sid not in self.cc_active and ensure_utc(identity.created_at) < self.now - PRESENCE_WINDOW:
            return ChannelPresence.ABSENT
        return ChannelPresence.UNKNOWN

    def active_ids(self) -> set[str]:
        """Sessions that may be present or unknown: everything else is absent."""
        displayed = {v.thread_id for v in self.windows.windows if v.thread_id}
        return {*self.registry.live, *displayed, *self.unconfirmed, *self.cc_active}

    def cc_session_name(self, session_id: str) -> str:
        """The name Claude Code shows for a present session (display only, never an address)."""
        record = self.registry.live.get(session_id)
        return record.name if record is not None else ""

    def registry_folder(self, session_id: str) -> Path | None:
        """The config folder whose registry holds the session's live record, or None.

        Not the folder a request is bound to: that one is the caller's.
        """
        return self.registry.found_in.get(session_id)


def codex_host_process(parent_pid: object) -> tuple[int, float] | None:
    """Identify the local Codex host, allowing for the command hook's shell."""
    if type(parent_pid) is not int or not 0 < parent_pid <= 2**31 - 1:
        return None
    try:
        process = psutil.Process(parent_pid)
        # A shell running a single command may have already exec'd the hook.
        if process.name() in {"sh", "bash", "zsh", "dash", "fish", "pwsh", "powershell.exe", "cmd.exe"}:
            process = process.parent()
        if process is None:
            return None
        name = process.name().removesuffix(".exe")
        if name == "codex" or name.startswith("codex-"):
            return process.pid, codex_windows.codex_process_start(process)
    except (psutil.Error, OSError):
        return None
    return None


def codex_state(windows: codex_windows.WindowSnapshot, session_id: str) -> ChannelPresence:
    """A shared daemon holding a writer does not by itself identify an open client."""
    candidates = windows.targets.get(session_id, ())
    if codex_views.selected(windows, session_id) is not None:
        return ChannelPresence.PRESENT
    if candidates or not windows.complete or any(v.thread_id == session_id for v in windows.windows):
        return ChannelPresence.UNKNOWN
    return ChannelPresence.ABSENT


def codex_window_open(session_id: str, seconds: float) -> bool:
    """Whether a Codex session's window is seen open; False when that is not known in ``seconds``. Blocking."""
    seen: queue.SimpleQueue[ChannelPresence] = queue.SimpleQueue()

    def look() -> None:
        state = ChannelPresence.UNKNOWN
        try:
            state = codex_state(codex_views.snapshot(refresh=True), session_id)
        except Exception:  # noqa: BLE001 - not known is an answer
            logger.exception("the Codex windows could not be looked at")
        seen.put(state)

    # A thread of its own: a look that hangs is left behind, as a judgement is (tool_guard.judge).
    threading.Thread(target=look, name="codex-window-look", daemon=True).start()
    try:
        return seen.get(timeout=seconds) == ChannelPresence.PRESENT
    except queue.Empty:
        logger.warning("no look at the Codex windows within %.1f s", seconds)
        return False


def _unconfirmed_hosts(hosts: list[tuple[str, int, float]], windows: codex_windows.WindowSnapshot) -> frozenset[str]:
    """A missing lock cannot release a name while the observed process still runs."""
    uncertain = set()
    for sid, pid, started in hosts:
        if sid in windows.targets:
            continue
        try:
            codex_windows.verified_process(pid, started, live=True)
            uncertain.add(sid)
        except (psutil.NoSuchProcess, codex_windows.ProcessChangedError):
            continue
        except (psutil.Error, OSError):
            uncertain.add(sid)
    return frozenset(uncertain)


def _started_by_this_process(record: session_registry.SessionRecord) -> bool:
    if record.started_at is None or record.pid <= 0:
        return False
    try:
        created = psutil.Process(record.pid).create_time()
    except (psutil.Error, OSError):
        return False
    return record.started_at.timestamp() >= created - _START_TOLERANCE_S


def _live(record: session_registry.SessionRecord) -> bool:
    return (bool(record.session_id) and record.kind == "interactive"
            and record.entrypoint != _SDK_ENTRYPOINT and _started_by_this_process(record))


def _read(folders: Iterable[Path]) -> _Registry:
    """Read these registry folders (blocking: run on a thread)."""
    live: dict[str, session_registry.SessionRecord] = {}
    found_in: dict[str, Path] = {}
    whole: set[Path] = set()
    for folder in folders:
        with cc_config_scope.bound(folder):
            records, complete = session_registry.read_sessions_checked()
        if complete:
            whole.add(folder)
        for record in records:
            if record.session_id not in live and _live(record):
                live[record.session_id] = record
                found_in[record.session_id] = folder
    return _Registry(live=live, found_in=found_in, whole=frozenset(whole))


async def project(store: ChannelIdentityStore, project_id: str, *, now: datetime | None = None) -> Presence:
    """The presence of every session of a project with a channel identity."""
    now = now or utc_now()
    since = now - PRESENCE_WINDOW
    windows = await asyncio.to_thread(codex_views.snapshot, refresh=True)
    hosts = await store.codex_hosts(project_id)
    return await _observed(
        now, await store.cc_sessions(project_id),
        windows=windows, unconfirmed=await asyncio.to_thread(_unconfirmed_hosts, hosts, windows),
        cc_active=await store.leader_activity(project_id=project_id, harness=HarnessId.CLAUDE_CODE, since=since),
    )


async def of(store: ChannelIdentityStore, identity: ChannelSessionIdentity,
             *, now: datetime | None = None) -> ChannelPresence:
    """One session's presence (the same judgement as :func:`project`, reading only its folders)."""
    now = now or utc_now()
    if identity.harness == HarnessId.CODEX:
        windows = await asyncio.to_thread(codex_views.snapshot, refresh=True)
        state = codex_state(windows, identity.session_id)
        if state == ChannelPresence.ABSENT:
            hosts = await store.codex_hosts(identity.project_id, identity.session_id)
            if await asyncio.to_thread(_unconfirmed_hosts, hosts, windows):
                return ChannelPresence.UNKNOWN
        return state
    active = await store.leader_activity(session_ids=[identity.session_id], project_id=identity.project_id,
                                         harness=identity.harness, since=now - PRESENCE_WINDOW)
    presence = await _observed(now, [identity.session_id], windows=codex_windows.WindowSnapshot({}, False),
                               cc_active=active)
    return presence.state(identity)


async def _observed(now: datetime, cc_sessions: list[str], *, windows: codex_windows.WindowSnapshot,
                    cc_active: Mapping[str, datetime], unconfirmed: frozenset[str] = frozenset()) -> Presence:
    """A presence snapshot; registries are read only when there are Claude Code sessions to judge."""
    observed = Presence(now=now, windows=windows, unconfirmed=unconfirmed, cc_active=cc_active,
                        open_window_ids=frozenset(codex_views.public_id(view) for view in windows.windows))
    if not cc_sessions:
        return observed
    folders = await cc_config_scope.folders_for(cc_sessions)
    read = sorted({own_cc_config_dir(), cc_config_dir(), *folders.values()})
    return replace(observed, registry=await asyncio.to_thread(_read, read), folders=folders)
