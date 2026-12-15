"""Deliver a fixed unread pointer to a verified, independent Orca pane on demand."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from aiteam import executables
from aiteam.api import codex_turn
from aiteam.api.codex_windows import OrcaPane, WindowTarget
from aiteam.api.wake_push.transport import TransportResult
from aiteam.types import WakeReason, WakeStage

ORCA_TIMEOUT_SECONDS = 6


class QueueFallback(StrEnum):
    """A fixed ledger code. Screen contents and transport output never enter the receipt."""

    WINDOW = "orca_window_unverified"
    IDLE = "orca_idle"
    UNKNOWN = "orca_turn_unknown"
    CLI = "orca_cli_unavailable"
    PROMPT = "orca_prompt_unverified"
    DRAFT = "orca_draft_present"
    REFUSED = "orca_input_refused"
    TIMEOUT = "orca_preflight_timeout"


def _find() -> Path | None:
    return executables.find("orca", candidates=executables.orca_candidates())


def _idle(writer: WindowTarget) -> bool | None:
    turn = codex_turn.observe(writer)
    return turn.state == "idle" if turn is not None else None


async def _run(argv: list[str | Path]) -> dict:
    """No ambient pairing or remote routing. Drop screen text and diagnostics after use."""
    env = {"PATH": os.defpath, "HOME": str(Path.home())}
    child = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(ORCA_TIMEOUT_SECONDS):
            stdout, _ = await child.communicate()
    except BaseException:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.wait()
        raise
    if child.returncode:
        return {}
    try:
        value = json.loads(stdout)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _payload(reply: dict, key: str) -> dict:
    result = reply.get("result")
    obj = result.get(key) if reply.get("ok") is True and isinstance(result, dict) else None
    return obj if isinstance(obj, dict) else {}


def _incarnation(pane: OrcaPane, info: dict) -> str | None:
    tab, leaf = pane.pane_key.split(":")
    required = {"handle": pane.handle, "worktreeId": pane.worktree, "tabId": tab, "leafId": leaf,
                "executionHostId": "local", "agentIdentity": "codex"}
    if any(info.get(key) != value for key, value in required.items()):
        return None
    if (info.get("connected") is not True or info.get("writable") is not True
            or info.get("orphaned") is not False or info.get("agentWait") is not None):
        return None
    value = info.get("incarnationId")
    try:
        return value if isinstance(value, str) and str(UUID(value)) == value else None
    except ValueError:
        return None


def _empty_prompt(pane: OrcaPane, screen: dict, incarnation: str) -> bool:
    # A text-plus-enter operation would submit a pre-existing draft along with our reminder.
    if (screen.get("handle") != pane.handle or screen.get("status") != "running"
            or screen.get("source") != "screen" or "draft" in screen
            or screen.get("incarnationId", incarnation) != incarnation):
        return False
    lines = screen.get("tail")
    if not isinstance(lines, list) or not 3 <= len(lines) <= 6 or not all(isinstance(line, str) for line in lines):
        return False
    # Narrow panes can put one status segment on the next line. Reject scroll mode,
    # custom prompts and unknown controls even when an old placeholder is visible.
    if not lines[-1].strip().startswith("← for agents · ? for shortcuts"):
        return False
    footer = lines[:-1]
    if footer[-1].startswith("  · "):
        footer = footer[:-1]
    if len(footer) < 2:
        return False
    prompt, status = footer[-2:]
    return (prompt.strip() == "› Ask Codex to do anything" and status.startswith("  ")
            and " · " in status.strip())


def _uncertain() -> TransportResult:
    return TransportResult(WakeStage.ATTEMPTED, WakeReason.CODEX_WRITE_UNCERTAIN,
                           target_idle=False, codex_route="orca_input")


def _outcome(reply: dict, pane: OrcaPane, incarnation: str, expected_bytes: int) -> TransportResult | QueueFallback:
    sent = _payload(reply, "send")
    if sent.get("handle") != pane.handle:
        return _uncertain()
    written = sent.get("bytesWritten")
    prompt = sent.get("prompt")
    if sent.get("accepted") is False and type(written) is int and written == 0 and prompt is None:
        return QueueFallback.REFUSED
    if (sent.get("accepted") is not True or type(written) is not int or written != expected_bytes
            or not isinstance(prompt, dict) or prompt.get("processIncarnation") != incarnation):
        return _uncertain()
    stages = prompt.get("stages")
    if not isinstance(stages, list) or "input_accepted" not in stages:
        return _uncertain()
    observed = (prompt.get("provider") == "codex" and prompt.get("observation") == "supported"
                and "turn_started" in stages)
    route = "orca_submit" if observed else "orca_input"
    return TransportResult(WakeStage.WRITTEN, target_idle=False, codex_route=route)


async def submit(pane: OrcaPane, writer: WindowTarget, text: str, *,
                 verify: Callable[[], Awaitable[bool]]) -> TransportResult | QueueFallback:
    """Return a fallback only when no input could have reached the pane."""
    try:
        idle = await asyncio.to_thread(_idle, writer)
        if idle is None:
            return QueueFallback.UNKNOWN
        if idle:
            return QueueFallback.IDLE
        binary = await asyncio.to_thread(_find)
        if binary is None:
            return QueueFallback.CLI
        show = await _run([binary, "terminal", "show", "--terminal", pane.handle, "--environment", "local", "--json"])
        incarnation = _incarnation(pane, _payload(show, "terminal"))
        if not incarnation:
            return QueueFallback.WINDOW
        screen = await _run([binary, "terminal", "read", "--terminal", pane.handle, "--screen", "--limit", "6",
                             "--environment", "local", "--json"])
        surface = _payload(screen, "terminal")
        if not _empty_prompt(pane, surface, incarnation):
            return QueueFallback.DRAFT if "draft" in surface else QueueFallback.PROMPT
    except TimeoutError:
        return QueueFallback.TIMEOUT
    except (OSError, ValueError):
        return QueueFallback.CLI
    if not await verify():
        return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_WINDOW_UNKNOWN)
    try:
        reply = await _run([binary, "terminal", "send", "--terminal", pane.handle, "--text", text,
                            "--enter", "--wait-submit", "2", "--environment", "local", "--json"])
    except OSError:
        return _uncertain()
    # The local terminal acknowledges the UTF-8 pointer and one terminating CR.
    return _outcome(reply, pane, incarnation, len(text.encode("utf-8")) + 1)
