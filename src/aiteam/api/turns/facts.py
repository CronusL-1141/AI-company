"""What a host's adapter tells about the session, and what comes back."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, NamedTuple

from aiteam.hooks import brief_text
from aiteam.hooks.agent_watermark import SILENT, Said


@dataclass(frozen=True)
class Brief:
    """What a start of this host's sessions says, as far as a prompt can owe it."""

    head: bool = True  # the project and its task wall come before the direction memories
    memory_header: str = brief_text.MEMORY_HEADER
    ready: str = ""    # goes before all of it: the start said the service was not up yet


@dataclass(frozen=True)
class Session:
    """The session an event is from. What its host does not know stays at the default."""

    host: Literal["cc", "codex"]
    id: str
    cwd: str
    transcript: str = ""
    config_dir: str = ""   # the host's config folder it runs from
    project: str = ""      # the project its registration names, instead of its folder's
    project_dir: str = ""  # the folder it was opened in, when that is not ``cwd``
    reader: str = ""       # the channel reader its kind of session reads as
    entrypoint: str = ""   # how it was opened, as the host names it
    tui_env: str = ""      # the renderer its environment forces
    language: str = ""     # the system language it runs in
    cli_hint: str = ""     # the brief's line on where the ``aiteam`` command is
    brief: Brief = Brief()
    one_line: bool = False  # its host shows the user one line of an answer


@dataclass(frozen=True)
class Wake:
    """The message that woke the session, as its prompt spells it (aiteam.api.wake_push.prompt_wake)."""

    id: str
    proof: str  # ties it to this very turn


@dataclass(frozen=True)
class Prompt:
    """What the host's side adds to a prompt."""

    context_hint: str = ""     # how full the context is, once that is worth saying
    deliveries: Said = SILENT  # what to say about the sub-agent reports this prompt carries
    orphaned: bool = False     # OS was removed from this host; only its hooks are left
    wake: Wake | None = None   # nobody typed it: a wake message became this prompt


@dataclass(frozen=True)
class SubagentStart:
    agent_id: str    # as the host names this run
    agent_name: str
    task_id: str = ""  # the task its dispatch names
    teams: tuple[tuple[str, list[str]], ...] = ()  # (team, member names) of the session's teams


class Refused(NamedTuple):
    """A tool call that must not run."""

    line: str         # why, as the user reads it; "" when it could not be had
    explanation: str  # what the model is told


class Answer(NamedTuple):
    said: Said = SILENT
    refused: Refused | None = None  # a tool call about to run; nothing else is then said
    retry: bool | None = None  # a refused tool call: whether the model may repeat it
    stop: bool = False  # a prompt nothing is left to do for: the turn ends here, and nothing else is said
    # Awaited once the answer went out, with whether it reached the host: what was said is
    # on record only then, so that an answer nobody got is given again.
    sent: Callable[[bool], Awaitable[None]] | None = None
