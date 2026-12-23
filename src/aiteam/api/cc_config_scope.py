"""Which Claude Code config folder an API request is about (docs/config-dir-compat-design.md §4.2).

The API is one process for every session on the machine, and sessions can run
from different config folders (CLAUDE_CONFIG_DIR). A session tells the API its
folder in two ways:

* its MCP server sends ``X-CC-Config-Dir`` (percent-encoded, like ``X-Project-Dir``)
  with ``X-CC-Session-Id`` on every call;
* its hooks put ``config_dir`` in the facts of ``POST /api/notices/pending`` at
  session start and on every prompt.

A hook event says it too: Claude Code keeps every transcript under
``<config folder>/projects/``, and every event carries ``transcript_path``. That is
what binds an event that arrives before its session's first facts (the session
start's events race each other).

The API remembers session id -> folder in memory and in a local table
(``cc_session_config_dirs``, aiteam.storage.cc_session_config_dirs), so a restart
forgets nothing: a session idle since the restart is still looked for in its own
folder's session registry. Memory answers first and the table when memory has
nothing; what the table says, a folder or none, is then kept in memory. A folder
is stored when a session reports it to this process for the first time or reports
another one, and storing one drops the rows not seen for 30 days. Only live
reports are kept: an MCP call, a prompt's facts, and a hook event the translator
handles that is neither a duplicate nor a redelivery. A redelivered event may come
from before the session moved; the session's next live event says where it is.
Whatever reads a session's folder (presence, a request's binding) asks
``folders_for`` or ``folder_for``.

For the length of a request the API binds the folder of the session the request
is about in the path section (``hook_core.bind_cc_config_dir``). ``cc_config_dir()``
then answers for that session wherever the request's work reads it, threads and
tasks it starts included (they copy the context). With no folder for the request,
the API's own environment answers (``own_cc_config_dir``).

Work that is about no request (the state reaper's cycle) runs unbound, on the
API's own folder.

The binding and the table are for reading only. Anything the API writes into a
config folder (agent templates, the default model, installed copies) goes to its
own folder (``own_cc_config_dir``): a folder named in a request is taken on the
requester's word, and a request must not be able to make the API create or change
files wherever it likes.
"""

from __future__ import annotations

import contextlib
import logging
import sys
import urllib.parse
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from datetime import timedelta
from pathlib import Path

from starlette.types import ASGIApp, Receive, Scope, Send

from aiteam.clock import utc_now
from aiteam.hooks import hook_core
from aiteam.paths import bind_cc_config_dir, unbind_cc_config_dir
from aiteam.storage.cc_session_config_dirs import CcSessionConfigDirStore

logger = logging.getLogger(__name__)

# The hook modules the API uses (user_notice, agent_watermark) find hook_core under the name it has
# beside them as scripts; one they loaded for themselves would not know what is bound here.
sys.modules["hook_core"] = hook_core

HEADER = "X-CC-Config-Dir"
SESSION_HEADER = "X-CC-Session-Id"
_HEADER_KEY = HEADER.lower().encode("ascii")
_SESSION_HEADER_KEY = SESSION_HEADER.lower().encode("ascii")
MAX_PATH_CHARS = 4096
MAX_SESSION_ID_CHARS = 256
# Sessions remembered, oldest dropped first; the table still has them.
MAX_SESSIONS = 4096
# A stored folder not seen for this long goes when another one is stored.
FORGET_AFTER = timedelta(days=30)

# Session id -> its folder, or None where the table had none.
_by_session: OrderedDict[str, Path | None] = OrderedDict()


def accept(raw: object) -> Path | None:
    """A reported folder as a path, or None: absolute, no ``..`` segment, no NUL, of sane length.

    It selects which folder's files the API reads for that session. Links are not
    resolved (a config folder may be one), so a parent segment is refused by its
    spelling: a reported folder names one place, never a way out of another.
    """
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH_CHARS or "\x00" in raw:
        return None
    folder = Path(raw)
    return folder if folder.is_absolute() and ".." not in folder.parts else None


def folder_of_transcript(transcript_path: object) -> Path | None:
    """The config folder a Claude Code transcript lives in: the parent of its nearest ``projects/``.

    Main transcripts sit at ``projects/<slug>/<session>.jsonl``, sub-agent ones a few
    levels deeper; no level below ``projects/`` is named ``projects`` (slugs start
    with "-", the rest are ids and fixed names).
    """
    path = accept(transcript_path)
    return next((parent.parent for parent in path.parents if parent.name == "projects"), None) if path else None


def _session(raw: object) -> str:
    """A reported session id, or "" for none (not a string, empty, or longer than any host's)."""
    return raw if isinstance(raw, str) and 0 < len(raw) <= MAX_SESSION_ID_CHARS else ""


def _put(session_id: str, folder: Path | None) -> None:
    _by_session[session_id] = folder
    _by_session.move_to_end(session_id)
    while len(_by_session) > MAX_SESSIONS:
        _by_session.popitem(last=False)


def _store() -> CcSessionConfigDirStore | None:
    """The table, or None outside the API's lifetime (memory only then)."""
    from aiteam.api.deps import repository_if_started  # deps imports modules that import this one

    repo = repository_if_started()
    return CcSessionConfigDirStore(repo.db_url) if repo is not None else None


async def folders_for(session_ids: Iterable[str]) -> dict[str, Path]:
    """The folder each of these sessions last reported, for those that did: memory first, then the table."""
    known: dict[str, Path | None] = {}
    missing: list[str] = []
    for session_id in dict.fromkeys(session_ids):
        if session_id in _by_session:
            _by_session.move_to_end(session_id)
            known[session_id] = _by_session[session_id]
        elif session_id:
            missing.append(session_id)
    for session_id, stored in (await _stored(missing)).items():
        if session_id not in _by_session:  # a report that came in while the table was read is newer
            _put(session_id, stored)
        known[session_id] = _by_session.get(session_id, stored)
    return {session_id: folder for session_id, folder in known.items() if folder is not None}


async def _stored(session_ids: list[str]) -> dict[str, Path | None]:
    """The table's answer for each of these sessions; empty when it could not be asked."""
    store = _store()
    if not session_ids or store is None:
        return {}
    try:
        rows = await store.get_many(session_ids)
    except Exception:  # noqa: BLE001 - finding a folder never fails the request
        logger.warning("could not read the stored config folders", exc_info=True)
        return {}
    return {session_id: Path(rows[session_id]) if session_id in rows else None for session_id in session_ids}


def _first(reported: tuple[Path | None, ...]) -> Path | None:
    return next((candidate for candidate in reported if candidate is not None), None)


async def folder_for(session_id: object, *reported: Path | None) -> Path | None:
    """The first folder a request reports, else the folder its session last reported. Keeps nothing."""
    folder = _first(reported)
    if folder is not None:
        return folder
    session_id = _session(session_id)
    return (await folders_for([session_id])).get(session_id)


async def session_folder(session_id: object, *reported: Path | None) -> Path | None:
    """:func:`folder_for` for a live request, whose report is kept."""
    folder = _first(reported)
    if folder is None:
        return await folder_for(session_id)
    await keep(session_id, folder)
    return folder


async def keep(session_id: object, folder: Path | None) -> None:
    """Keep the folder a session reports live: stored when new to this process or moved."""
    session_id = _session(session_id)
    if not session_id or folder is None or _by_session.get(session_id) == folder:
        return
    store = _store()
    if store is not None:
        now = utc_now()
        try:
            await store.save(session_id, str(folder), seen_at=now, forget_before=now - FORGET_AFTER)
        except Exception:  # noqa: BLE001 - keeping a folder never fails the request
            logger.warning("could not store the config folder of session %s", session_id[:8], exc_info=True)
            return  # memory unchanged: the session's next report stores it
    _put(session_id, folder)


def forget_all() -> None:
    """Drop every remembered session, as an API restart does; the table keeps them (tests)."""
    _by_session.clear()


@contextlib.contextmanager
def bound(folder: Path | None) -> Iterator[None]:
    """Answer for ``folder`` inside the block; None leaves whatever is bound already."""
    if folder is None:
        yield
        return
    token = bind_cc_config_dir(folder)
    try:
        yield
    finally:
        unbind_cc_config_dir(token)


def _header(scope: Scope, key: bytes) -> str:
    raw = next((value for name, value in scope.get("headers", []) if name.lower() == key), b"")
    return urllib.parse.unquote(raw.decode("latin-1"))


class CcConfigScopeMiddleware:
    """Bind the config folder an MCP call names (or its session reported earlier) for the request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        folder = await session_folder(_header(scope, _SESSION_HEADER_KEY), accept(_header(scope, _HEADER_KEY)))
        with bound(folder):
            await self.app(scope, receive, send)
