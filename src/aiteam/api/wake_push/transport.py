"""The transports' interface: what a host's transport is given and what it answers.

One transport per target host (design sections 5.2, 5.4). Registration: the
module ``aiteam.api.wake_push.claude_code`` (batch S4) or ``aiteam.api.wake_push.codex``
(batch S5) defines a module-level ``TRANSPORT`` implementing ``Transport``;
aiteam.api.wake_push.registry imports both and builds ``TRANSPORTS``. A host whose
module is missing cannot be woken: its side reports unavailable (``no_transport``)
and the push code passes it by. Reason codes are ``aiteam.types.WakeReason`` values
(``unavailable`` answers a ``WakeUnavailable`` one). The entry
(aiteam.api.wake_push.entry) asks a transport three things, in this order:

1. ``unavailable()``: once per process, whether the host can be pushed to at all
   from here (a reason code such as ``platform_unsupported`` or
   ``codex_cli_missing``, or None). Availability (aiteam.api.wake_push.switches)
   reports it.
2. ``unreachable(target)``: per target, before the merge rules and the budget,
   whether this session can be reached (``protocol_mismatch``, ``api_ancestor``,
   ``socket_invalid``...). A reason skips it, uncounted; no other session is tried.
3. ``deliver(target, push)``: once, after the row is reserved and the switch read
   again. It renders the template from ``push`` and writes it: no retry, no second
   path. It answers with a ``TransportResult``; the entry writes that into the
   ledger row. A transport never touches the database.

``Push`` carries only what the template may use: never a message's text, its
sender's name or a session's name. Merging, the budget and a Codex thread's
pending push (``thread_pending``) are the push policy's (aiteam.api.wake_push.policy),
judged before a row is reserved.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from aiteam.types import HarnessId, WakeSender, WakeSource, WakeStage


@dataclass(frozen=True)
class Target:
    """The session a push goes to."""

    session_id: str  # Claude Code session id, or Codex thread id
    harness: HarnessId
    project_id: str
    cwd: str  # the session's working folder (for the template's language)
    # The session's own host config folder, never the one the sending request is bound to.
    # Claude Code: the config folder whose session registry holds its live record (where
    # presence found it). Codex: the Codex home the thread's own hooks reported. None
    # when it is not known.
    config_dir: Path | None


@dataclass(frozen=True)
class Push:
    """The template's inputs for one push (design §5.3)."""

    channel: str  # validated at write time; the template checks it again
    unread: int  # the mentioned name's unread messages on the channel, at least 1
    from_host: WakeSender  # claude / codex / lan
    # The sending Claude Code session's id as its request header said it, "" otherwise:
    # only the template's display number is taken from it, never a decision.
    from_session: str
    source: WakeSource  # which caller handed the message over


@dataclass(frozen=True)
class TransportResult:
    """What a delivery came to, as the ledger records it.

    ``stage``: ``written`` (bytes written, or the command exited 0), ``failed``
    (``reason`` says how), or ``skipped`` (nothing was sent, e.g. ``template_invalid``;
    a skipped row does not count as an attempt). ``reason`` is a WakeReason value.
    """

    stage: WakeStage
    reason: str = ""
    # A failure's detail for the ledger (e.g. codex queue's stderr): cleaned by the
    # transport; the ledger keeps its first aiteam.storage.wake_push.DETAIL_MAX_CHARS
    # characters. Never a message's text.
    detail: str = ""


class Transport(Protocol):
    """A host's transport (CC: the session's inbox socket, Codex: ``codex queue``)."""

    async def unavailable(self) -> str | None:
        """Why this process cannot push to the host at all, or None. Judged once per process."""

    async def unreachable(self, target: Target) -> str | None:
        """Why this session cannot be pushed to now, or None."""

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        """Render the template and write it once."""
