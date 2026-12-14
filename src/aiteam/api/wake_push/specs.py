"""Wake policy by message origin (wake-native-local-design §3.8)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from aiteam.api.wake_push.template import display_number, render, render_local
from aiteam.api.wake_push.transport import Push, Target
from aiteam.types import WAKE_MESSAGE_TABLE, WakeSource


@dataclass(frozen=True)
class SourceSpec:
    allow_unknown_sender: bool
    allow_renamed_recipient: bool
    renderer: Callable[..., str]
    render_args: Callable[[Target, Push, str], tuple[object, ...]]
    merge: bool
    advance_on_turn: bool
    check_source: bool


def _local_args(target: Target, push: Push, language: str) -> tuple[object, ...]:
    return (push.channel, push.mention, push.sender, push.from_host, push.content, target.harness, language,
            push.codex_wake_id, target.project_id, push.reply_to)


def _pointer_args(_target: Target, push: Push, language: str) -> tuple[object, ...]:
    return push.channel, push.unread, push.from_host, display_number(push.from_session), language


SOURCE_SPECS = {
    WakeSource.CHANNEL: SourceSpec(
        allow_unknown_sender=True, allow_renamed_recipient=True, renderer=render_local, render_args=_local_args,
        merge=False, advance_on_turn=True, check_source=False,
    ),
    WakeSource.LAN: SourceSpec(
        allow_unknown_sender=False, allow_renamed_recipient=False, renderer=render, render_args=_pointer_args,
        merge=True, advance_on_turn=False, check_source=True,
    ),
}


def spec_for(source: WakeSource) -> SourceSpec:
    return SOURCE_SPECS[source]


def delivery_sources() -> frozenset[str]:
    """The message sources whose written rows a turn can mark delivered."""
    return frozenset(table for source, table in WAKE_MESSAGE_TABLE.items() if spec_for(source).advance_on_turn)
