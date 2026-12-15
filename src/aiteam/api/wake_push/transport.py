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
   whether this session can be reached (``protocol_mismatch``,
   ``socket_invalid``...). The selected session's reason or skipped result enters the ledger.
3. ``deliver(target, push)``: once, after the row is reserved and the switch read
   again. It renders the template from ``push`` and writes it: no retry, no second
   path. It answers with a ``TransportResult``; the entry writes that into the
   ledger row. A transport never touches the database.

``Push`` supplies the inputs for local messages and LAN pointers. The source
specification selects which renderer receives them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from aiteam.types import HarnessId, WakeSender, WakeSource, WakeStage

if TYPE_CHECKING:
    from aiteam.api.codex_windows import CodexWindow, WindowTarget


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
    # Codex only: state directory override observed in the target process environment.
    codex_sqlite_home: Path | None = None
    codex_window: WindowTarget | None = field(default=None, repr=False)
    display: CodexWindow | None = field(default=None, repr=False)
    receipt_id: str | None = field(default=None, repr=False, compare=False)
    window_id: str | None = field(default=None, repr=False)
    # A newer hook report can arrive after address selection and before dispatch.
    read_home: Callable[[str], Awaitable[Path | None]] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Push:
    """The template inputs for a local message or LAN pointer."""

    channel: str  # validated at write time; the template checks it again
    unread: int  # the mentioned name's unread messages on the channel, at least 1
    from_host: WakeSender  # claude / codex / lan
    # The sending Claude Code session's id as its request header said it, "" otherwise:
    # only the template's display number is taken from it, never a decision.
    from_session: str
    source: WakeSource  # which caller handed the message over
    mention: str = ""  # the recipient session's current name in local text
    sender: str = ""
    content: str = field(default="", repr=False)
    codex_wake_id: str | None = field(default=None, repr=False)
    reply_to: str = ""  # current project name verified by the push entry


@dataclass(frozen=True)
class TransportResult:
    """What a delivery came to, as the ledger records it.

    ``stage``: ``written`` (bytes written, or the command exited 0), ``failed``
    (``reason`` says how), or ``skipped`` (nothing was sent, e.g. ``template_invalid``;
    a skipped row does not count as an attempt). ``reason`` is a WakeReason value.
    """

    stage: WakeStage
    reason: str = ""
    # Non-message metadata for the ledger, such as which Codex home the child used.
    detail: str = ""
    # None without a verified turn observation. Direct Orca input requires a non-idle turn.
    target_idle: bool | None = None
    queue_item_id: str | None = None
    # The native operation the receiving host accepted, independently of intake.
    codex_route: str = ""


class Transport(Protocol):
    """A host's transport (CC: the session's inbox socket, Codex: ``codex queue``)."""

    async def unavailable(self) -> str | None:
        """Why this process cannot push to the host at all, or None. Judged once per process."""

    async def unreachable(self, target: Target) -> str | TransportResult | None:
        """A reason or a skipped result with detail, or None if this session can be pushed to."""

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        """Render the template and write it once."""
