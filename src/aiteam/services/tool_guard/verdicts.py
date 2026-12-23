"""What the guards conclude about a tool call, in no host's format."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import NamedTuple


@dataclass(frozen=True)
class Refusal:
    """The call must not run."""

    message: str  # the whole explanation, for the model
    notice: str  # the notice entry whose line tells the user (services/notices/catalog.py)
    params: dict = field(default_factory=dict)
    variant: str = ""


class RefusedError(Exception):
    """Raised by the guard that refuses, where it finds out: nothing after it is looked at."""

    def __init__(self, refusal: Refusal):
        super().__init__(refusal.message)
        self.refusal = refusal


class BranchSwitch(NamedTuple):
    """The branch under a session changed since its last commit there."""

    checkout: str
    recorded: str
    current: str


@dataclass(frozen=True)
class Judgement:
    """A refusal, or what to say to the model and the user while the call runs."""

    refusal: Refusal | None = None
    advice: tuple[str, ...] = ()
    switches: tuple[BranchSwitch, ...] = ()


@dataclass(frozen=True)
class Host:
    """How the guards' texts name the program that asked, and the model in it."""

    name: str
    model: str


@dataclass(frozen=True)
class Limit:
    """How long a judgement may take: `answer_s` to come to it, inside the `host_s` its host waits."""

    host_s: float
    answer_s: float
