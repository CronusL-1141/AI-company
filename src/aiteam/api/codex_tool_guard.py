"""Whether a command Codex is about to run is refused: its payload to facts, the judgement to an answer.

The judging is ``aiteam.services.tool_guard``'s and the user's line for a refusal is
``aiteam.api.tool_refusal``'s, for any host. Codex hears of refusals alone: the reminders
that come with a judgement stay unsaid.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import re
import threading
from collections.abc import Callable

import psutil

from aiteam.api import codex_views, session_presence, tool_refusal
from aiteam.api.codex_hook_adapter import text
from aiteam.api.language import resolve_language
from aiteam.api.turns.facts import Answer
from aiteam.hooks import session_facts
from aiteam.mcp.codex_hooks import EVENTS
from aiteam.paths import os_data_dir
from aiteam.services.tool_guard import branch_claim
from aiteam.services.tool_guard.judge import ShellCommand, judge_command
from aiteam.services.tool_guard.verdicts import Host, Limit
from aiteam.types import ChannelPresence, HarnessId

logger = logging.getLogger(__name__)

_CODEX = Host("Codex", "Codex")
# Codex runs the tool once the registered timeout is over: the judgement ends well inside it.
LIMIT = Limit(host_s=EVENTS[tool_refusal.EVENT].timeout_s, answer_s=8.0)
_SHELL = "Bash"  # the name Codex gives its command tools in a hook

# Codex tells a hook the folder the command runs in from this version on. Before, it told the session's,
# and a judgement could be about another repository. By what the calling process says of itself, not by the
# thread's ``cli_version`` (harness_version everywhere else in OS): that is the version the thread was
# opened with, and older and newer ones go on with it.
_KNOWS_THE_FOLDER = (0, 166, 0)
_CLIENT = re.compile(r"codex-mcp-client/(\d+)\.(\d+)\.(\d+)(-?)")

# The Codex commands whose one process runs any number of sessions, and outlives their windows: the app's
# and the editor's, and the background server a terminal hands its session to by itself.
_MANY_SESSIONS = frozenset({"app-server", "mcp-server", "remote-control"})


async def answer(payload: dict, thread_id: str, user_agent: str, limit: Limit = LIMIT) -> Answer:
    """The refusal of the command ``payload`` announces, if it must not run.

    ``thread_id``: who runs it, "" when not known; a sub-agent and a review commit in their session's name.
    ``user_agent``: what the calling Codex says it is.
    """
    if text(payload, "tool_name") != _SHELL:
        return Answer()
    given = payload.get("tool_input")
    command = text(given, "command") if isinstance(given, dict) else ""
    session_id, cwd = text(payload, "session_id"), text(payload, "cwd")
    if not (command and cwd):
        logger.info("Codex tool guard: a command of session %s not judged: its payload lacks it or its folder",
                    session_id)
        return Answer()
    if not _tells_the_folder(user_agent):
        logger.info("Codex tool guard: a command of session %s not judged: %r is no Codex since %s", session_id,
                    user_agent[:80], ".".join(map(str, _KNOWS_THE_FOLDER)))
        return Answer()
    notice_time = tool_refusal.NoticeTime(limit)
    committer = branch_claim.Committer(session_id, thread_id if thread_id != session_id else "",
                                       _own_process(session_id), HarnessId.CODEX, window_open)
    judgement = await judge_command(ShellCommand(command, cwd, committer, _CODEX), limit)
    if judgement.refusal is None:
        return Answer()
    asking = tool_refusal.Asking("codex", session_id, cwd, lambda: _language(session_id), "codex_tool_guard")
    return Answer(refused=await tool_refusal.refused(asking, judgement.refusal, notice_time.left()))


def _tells_the_folder(user_agent: str) -> bool:
    said = _CLIENT.match(user_agent)
    if said is None:
        return False
    version = tuple(map(int, said.groups()[:3]))
    return version > _KNOWS_THE_FOLDER or (version == _KNOWS_THE_FOLDER and not said[4])  # not a pre-release of it


def _own_process(session_id: str) -> Callable[[branch_claim.Processes], dict | None]:
    """How to find the Codex process that runs this session and no other: what its start left, held against `ps`."""

    def find(processes: branch_claim.Processes) -> dict | None:
        facts = _facts(session_id)
        process = branch_claim.runs_since(processes, facts.host_pid, facts.host_started)
        return None if process is None or _runs_many_sessions(facts.host_pid) else process

    return find


def _runs_many_sessions(pid: int) -> bool:
    """Whether this Codex process is a server for sessions; one that cannot be looked at may be."""
    try:
        return not _MANY_SESSIONS.isdisjoint(psutil.Process(pid).cmdline())
    except psutil.Error:
        return True


def _facts(session_id: str) -> session_facts.SessionFacts:
    return session_facts.load(os_data_dir(), None, session_id)


def _language(session_id: str) -> str:
    """'zh' or 'en' for what the session's user reads. Blocking, for a thread without an event loop."""
    return asyncio.run(resolve_language(host="codex", fallback_language=_facts(session_id).language))["effective"]


def window_open(session_id: str, seconds: float) -> bool:
    """Whether a Codex session's window is seen open; False when that is not known in ``seconds``. Blocking."""
    seen: queue.SimpleQueue[ChannelPresence] = queue.SimpleQueue()

    def look() -> None:
        state = ChannelPresence.UNKNOWN
        try:
            state = session_presence.codex_state(codex_views.snapshot(refresh=True), session_id)
        except Exception:  # noqa: BLE001 - not known is an answer
            logger.exception("Codex tool guard: the windows could not be looked at")
        seen.put(state)

    # A thread of its own: a look that hangs is left behind, as a judgement is (tool_guard.judge).
    threading.Thread(target=look, name="tool-guard-windows", daemon=True).start()
    try:
        return seen.get(timeout=seconds) == ChannelPresence.PRESENT
    except queue.Empty:
        logger.warning("Codex tool guard: no look at the windows within %.1f s", seconds)
        return False
