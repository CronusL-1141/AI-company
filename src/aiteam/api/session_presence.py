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
* Codex: a thread is present while its Leader row in the project saw activity in
  the last 12 hours, absent otherwise. There is no registry to read and an idle
  thread's row says offline; a thread that is not open queues what it is sent
  until it opens, and the window keeps long-closed threads out. Nothing about it
  lives in memory, so it is never unknown.

Registry files are read on a worker thread; nothing here writes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from aiteam.api import cc_config_scope, session_registry
from aiteam.clock import ensure_utc, utc_now
from aiteam.paths import cc_config_dir, own_cc_config_dir
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import ChannelPresence, ChannelSessionIdentity, HarnessId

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
    # Sessions whose Leader row saw activity within the window, by host.
    codex_active: Mapping[str, datetime] = field(default_factory=dict)
    cc_active: Mapping[str, datetime] = field(default_factory=dict)

    def state(self, identity: ChannelSessionIdentity) -> ChannelPresence:
        sid = identity.session_id
        if identity.harness == HarnessId.CODEX:
            return ChannelPresence.PRESENT if sid in self.codex_active else ChannelPresence.ABSENT
        if sid in self.registry.live:
            return ChannelPresence.PRESENT
        if self.folders.get(sid) in self.registry.whole:
            return ChannelPresence.ABSENT
        if sid not in self.cc_active and ensure_utc(identity.created_at) < self.now - PRESENCE_WINDOW:
            return ChannelPresence.ABSENT
        return ChannelPresence.UNKNOWN

    def active_ids(self) -> set[str]:
        """Sessions that may be present or unknown: everything else is absent."""
        return {*self.registry.live, *self.codex_active, *self.cc_active}

    def cc_session_name(self, session_id: str) -> str:
        """The name Claude Code shows for a present session (display only, never an address)."""
        record = self.registry.live.get(session_id)
        return record.name if record is not None else ""

    def registry_folder(self, session_id: str) -> Path | None:
        """The config folder whose registry holds the session's live record, or None.

        Not the folder a request is bound to: that one is the caller's.
        """
        return self.registry.found_in.get(session_id)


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
    return await _observed(
        now, await store.cc_sessions(project_id),
        codex_active=await store.leader_activity(project_id=project_id, harness=HarnessId.CODEX, since=since),
        cc_active=await store.leader_activity(project_id=project_id, harness=HarnessId.CLAUDE_CODE, since=since),
    )


async def of(store: ChannelIdentityStore, identity: ChannelSessionIdentity,
             *, now: datetime | None = None) -> ChannelPresence:
    """One session's presence (the same judgement as :func:`project`, reading only its folders)."""
    now = now or utc_now()
    active = await store.leader_activity(session_ids=[identity.session_id], project_id=identity.project_id,
                                         harness=identity.harness, since=now - PRESENCE_WINDOW)
    cc = identity.harness == HarnessId.CLAUDE_CODE
    presence = await _observed(now, [identity.session_id] if cc else [],
                               codex_active={} if cc else active, cc_active=active if cc else {})
    return presence.state(identity)


async def _observed(now: datetime, cc_sessions: list[str], *, codex_active: Mapping[str, datetime],
                    cc_active: Mapping[str, datetime]) -> Presence:
    """A presence snapshot; registries are read only when there are Claude Code sessions to judge."""
    if not cc_sessions:
        return Presence(now=now, codex_active=codex_active, cc_active=cc_active)
    folders = await cc_config_scope.folders_for(cc_sessions)
    read = sorted({own_cc_config_dir(), cc_config_dir(), *folders.values()})
    return Presence(now=now, registry=await asyncio.to_thread(_read, read), folders=folders,
                    codex_active=codex_active, cc_active=cc_active)
