#!/usr/bin/env python3
"""What only a process of the session can tell the service about it, written down at every start.

Claude Code posts a prompt or a sub-agent start to the service itself (http_hooks), and Codex
calls it over its MCP connection (aiteam.mcp.codex_hooks), so no process of the session runs
then and nobody reads its environment. The session-start hook stays a process: it saves these
facts before its first request, and the service loads them when the session's events arrive.
A file, not a request: a service that is still coming up finds them later, and one that
restarted finds them again.

One file per session, ``<data directory>/session-facts/<digest>.json``. A session without one
(opened before this release, or started without a data directory) has the defaults.

Standard library only: the hook loads this file by path.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import NamedTuple

FOLDER = "session-facts"
# A start rewrites the file; what no start has touched for this long goes with the next one written.
MAX_AGE_S = 30 * 24 * 3600


class SessionFacts(NamedTuple):
    """What a host's start does not know, or its events say themselves, stays at the default."""

    entrypoint: str = ""    # CLAUDE_CODE_ENTRYPOINT: how the session was started ("cli")
    tui_env: str = ""       # the renderer its side forces (user_notice.tui_env)
    language: str = ""      # the system language its environment names
    context_size: int = 0   # CLAUDE_CONTEXT_SIZE, the user's own window size; 0: not set
    project_dir: str = ""   # CLAUDE_PROJECT_DIR, where the session was launched
    cli_hint: str = ""      # the brief's line on where the ``aiteam`` command is, when PATH does not have it
    host_pid: int = 0       # the host's process this session runs in; 0: not known
    host_started: float = 0.0  # when that process started, epoch seconds: its number is given again later
    config_dir: str = ""    # the host's config folder it runs from, where the file is not named by it
    launch_id: str = ""     # AITEAM_LAUNCH_ID, the launch that opened its window


def _file(data_dir: Path, config_dir: Path | None, session_id: str) -> Path:
    """Named by config folder and id: two folders can share a data directory, and a copied transcript keeps its id.

    None for a host whose events do not say the folder (Codex): its id alone, as in the agents table.
    """
    key = f"{config_dir or ''}\n{session_id}".encode("utf-8", "replace")
    return data_dir / FOLDER / f"{hashlib.sha256(key).hexdigest()[:24]}.json"


def save(data_dir: Path, config_dir: Path | None, session_id: str, facts: SessionFacts) -> None:
    """Write this session's facts, never the data directory itself. Raises OSError."""
    path = _file(data_dir, config_dir, session_id)
    path.parent.mkdir(exist_ok=True)
    oldest = time.time() - MAX_AGE_S
    for old in path.parent.iterdir():
        try:
            if old.stat().st_mtime < oldest:
                old.unlink()
        except OSError:
            continue  # another start removed it first
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(facts._asdict()), encoding="utf-8")
    os.replace(temporary, path)


def load(data_dir: Path, config_dir: Path | None, session_id: str) -> SessionFacts:
    """This session's facts; a field missing or of another type has its default. Raises OSError but for no file."""
    try:
        saved = json.loads(_file(data_dir, config_dir, session_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return SessionFacts()
    if not isinstance(saved, dict):
        return SessionFacts()
    return SessionFacts(**{name: saved[name] for name, default in SessionFacts._field_defaults.items()
                           if type(saved.get(name)) is type(default)})
