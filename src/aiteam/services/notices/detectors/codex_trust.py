"""E16: compare the user's saved trust with normalized Codex declarations.

Algorithm evidence: local official openai/codex checkout at
0a2eb4696c26ac33204bcd255721ab30220a4774:
* hooks/src/engine/discovery.rs:505-566, 737-819 normalizes command handlers,
  hashes one matcher group, and distinguishes trusted/modified/untrusted.
* config/src/hook_config.rs:154-190 defines the serialized fields; conversion
  through TOML omits absent Options (no JSON nulls).
* config/src/fingerprint.rs:54-86 hashes recursively sorted compact UTF-8 JSON.
* hooks/src/lib.rs:92-124 defines event labels and positional state keys.
* mcp_tool handlers: discovery.rs and hook_config.rs at the releases 0.149.0 and
  0.180.0, which agree on the fields ``_CALL_FIELDS`` has.

These paths are relative to codex-rs/. On codex-cli 0.158.0 the trusted_hash
Codex wrote after "Trust all" matched ``trusted_hash`` byte for byte (2/2,
report 9ce574f1), for commands. On 0.180.0 the ``currentHash`` its app-server lists
(``hooks/list``) matched for every handler of both forms OS registers (7/7 and 9/9).
This is deliberately NOT the project's
hook-trust.lock hash. Unsupported declarations use only the documented weak
signal, and can never clear or downgrade a previously confirmed trust issue.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import exists, or_, select

from aiteam.desktop import layout
from aiteam.hooks import hook_versions
from aiteam.mcp import codex_hooks
from aiteam.services import codex_release, managed_paths
from aiteam.services.codex_home import configured_codex_home
from aiteam.services.notices.detectors import DetectContext, Finding, NoDataError, Scope
from aiteam.services.notices.detectors.codex_copies import (
    OBSERVER_DIRNAME,
    RECEIPT_NAME,
    codex_home,
    file_signature,
    read_bounded,
    read_receipt,
)
from aiteam.storage.connection import get_session
from aiteam.storage.models import AgentActivityModel, AgentModel, EventModel

_CACHE_SECONDS = 600
_MAX_CONFIG_BYTES = 1024 * 1024
_EVENTS = {
    "PreToolUse": "pre_tool_use", "PermissionRequest": "permission_request",
    "PostToolUse": "post_tool_use", "PreCompact": "pre_compact", "PostCompact": "post_compact",
    "SessionStart": "session_start", "SessionEnd": "session_end",
    "UserPromptSubmit": "user_prompt_submit", "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop", "Stop": "stop", "Interrupt": "interrupt",
}
_NO_MATCHER = {"user_prompt_submit", "stop", "interrupt"}
_CONTEXT = {"pre_tool_use", "post_tool_use", "session_start", "user_prompt_submit", "subagent_start"}
_COMMAND_FIELDS = {"type", "command", "commandWindows", "command_windows", "timeout", "async",
                   "statusMessage", "additionalContextLimit"}
# What every release that reads an mcp_tool handler hashes alike. onFailure, includeWorkspaceRoots and
# additionalContextLimit count in newer releases only, so with one of them the hash depends on the release.
_CALL_FIELDS = {"type", "server", "tool", "input", "timeout", "statusMessage"}


class UnsupportedDeclarationError(ValueError):
    """A declaration whose current host semantics we cannot establish."""


def trusted_hash(event: str, group: dict, handler: dict, *, windows: bool = False) -> str:
    """Codex's source-proven fingerprint for supported command and mcp_tool declarations."""
    event = _EVENTS.get(event, event)
    if event not in _EVENTS.values() or set(group) - {"matcher", "hooks"}:
        raise UnsupportedDeclarationError
    identity = {"event_name": event}
    if (matcher := _matcher(event, group)) is not None:
        identity["matcher"] = matcher
    if handler.get("type") == "command":
        normalized = _normalized_command(event, handler, windows=windows)
    elif handler.get("type") == "mcp_tool":
        normalized = _normalized_call(event, handler)
    else:
        raise UnsupportedDeclarationError
    status = handler.get("statusMessage")
    if status is not None:
        if not isinstance(status, str):
            raise UnsupportedDeclarationError
        normalized["statusMessage"] = status
    identity["hooks"] = [{**normalized, "type": handler["type"], "timeout": _timeout(event, handler)}]
    serialized = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(serialized.encode()).hexdigest()


def _matcher(event: str, group: dict) -> str | None:
    matcher = group.get("matcher")
    if matcher is not None and not isinstance(matcher, str):
        raise UnsupportedDeclarationError
    if event in _NO_MATCHER:
        return None
    if matcher not in (None, "", "*"):
        # Codex uses Rust regex. Decline constructs whose semantics differ
        # instead of labeling a declaration the host may reject as untrusted.
        if "(?" in matcher or re.search(r"\\[1-9]", matcher):
            raise UnsupportedDeclarationError
        try:
            re.compile(matcher)
        except re.error as exc:
            raise UnsupportedDeclarationError from exc
    return matcher


def _timeout(event: str, handler: dict) -> int:
    timeout = handler.get("timeout")
    if timeout is not None and (type(timeout) is not int or not 0 <= timeout <= 2**63 - 1):
        raise UnsupportedDeclarationError
    if event in {"session_end", "interrupt"}:
        return min(3, max(1, 1 if timeout is None else timeout))
    return max(1, 600 if timeout is None else timeout)


def _normalized_command(event: str, handler: dict, *, windows: bool) -> dict:
    if set(handler) - _COMMAND_FIELDS or {"commandWindows", "command_windows"} <= set(handler):
        raise UnsupportedDeclarationError
    command = handler.get("command")
    other = handler.get("commandWindows", handler.get("command_windows"))
    if not isinstance(command, str) or (other is not None and not isinstance(other, str)):
        raise UnsupportedDeclarationError
    if windows and other is not None:
        command = other
    asynchronous = handler.get("async", False)
    limit = handler.get("additionalContextLimit")
    if (not command.strip() or type(asynchronous) is not bool
            or (limit is not None and (type(limit) is not int or not 0 <= limit <= 2**63 - 1))):
        raise UnsupportedDeclarationError
    normalized = {"command": command, "async": asynchronous}
    if limit is not None and event in _CONTEXT and limit != 2500:
        normalized["additionalContextLimit"] = limit
    return normalized


def _normalized_call(event: str, handler: dict) -> dict:
    server, tool, fields = handler.get("server"), handler.get("tool"), handler.get("input", {})
    if (set(handler) - _CALL_FIELDS or event in {"session_end", "interrupt"}
            or not all(isinstance(name, str) and name.strip() for name in (server, tool))
            # Numbers and nested values go through TOML first, which can spell them another way.
            or not isinstance(fields, dict) or not all(isinstance(value, str) for value in fields.values())):
        raise UnsupportedDeclarationError
    return {"server": server, "tool": tool, "input": fields}


class AdapterHook(NamedTuple):
    path: Path
    program_root: Path | None = None


def adapter_hook(command: object, installed: Path) -> AdapterHook | None:
    """Find the script actually selected by a direct, Python, or fixed desktop command."""
    if not isinstance(command, str) or not command.strip():
        return None

    def references_install(text: str) -> bool:
        configured = configured_codex_home()
        aliases = [str(installed)]
        if configured:
            aliases.append(str(Path(configured) / "hooks" / OBSERVER_DIRNAME))
        if os.name == "nt":
            return any(alias.replace("/", "\\").lower() in text.replace("/", "\\").lower() for alias in aliases)
        return any(alias in text for alias in aliases)

    try:
        parts = hook_versions.command_args(command)
        shell = parts
        if os.name != "nt":
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
            lexer.whitespace_split = True
            lexer.commenters = ""
            shell = list(lexer)
    except ValueError as exc:
        raise UnsupportedDeclarationError from exc
    if any(token and all(char in ";&|<>()" for char in token) for token in shell) and references_install(command):
        raise UnsupportedDeclarationError
    operand = codex_release.hook_operand(parts)
    launcher = Path(parts[0])
    if operand is not None and operand.is_absolute():
        path = Path(operand)
        try:
            # The trust key can be canonical when the registered script uses an alias.
            if path.parent.resolve() != installed.resolve():
                return None
            if launcher.name.lower() not in {"aiteam-host", "aiteam-host.exe"}:
                return AdapterHook(path)
            receipt = read_receipt(installed.parent.parent)
            if receipt.get("provider") == "package":
                program_root = Path(receipt["program_root"])
                if launcher == layout.executable(program_root, "aiteam-host"):
                    return AdapterHook(path, program_root)
        except (OSError, RuntimeError, ValueError, NoDataError) as exc:
            raise UnsupportedDeclarationError from exc
    if launcher.name in {"echo", "printf"}:
        return None
    # Expansion, flags and shell/env wrappers are unknown, not unrelated.
    if references_install(command):
        raise UnsupportedDeclarationError
    return None


def _hook_states(home: Path, config: dict, manifest: dict) -> tuple[list[tuple[AdapterHook | None, str]], bool]:
    """Every OS registration (its script; None for a call to the service) with its native trust state,
    and whether some declaration could not be verified."""
    hooks = manifest.get("hooks")
    settings = config.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(settings, dict):
        raise NoDataError
    states = settings.get("state", {})
    if not isinstance(states, dict):
        raise NoDataError
    features = config.get("features", {})
    if not isinstance(features, dict):
        raise NoDataError
    # Native features applies aliases first and canonical entries afterwards.
    enabled = features.get("hooks", features.get("codex_hooks"))
    if enabled is not None and type(enabled) is not bool:
        raise NoDataError
    if enabled is False:
        raise NoDataError  # deliberate feature disable is not missing trust
    installed = home / "hooks" / OBSERVER_DIRNAME
    found: list[tuple[AdapterHook | None, str]] = []
    unknown = False
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise NoDataError
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise NoDataError
            for handler_index, handler in enumerate(group["hooks"]):
                if not isinstance(handler, dict):
                    raise NoDataError
                try:
                    hook = adapter_hook(codex_release.handler_command(handler), installed)
                    if hook is None and not codex_hooks.owns(handler):
                        continue
                    event_key = _EVENTS.get(event, event)
                    key = f"{home / 'hooks.json'}:{event_key}:{group_index}:{handler_index}"
                    state = states.get(key, {})
                    if not isinstance(state, dict) or ("enabled" in state and type(state["enabled"]) is not bool):
                        raise UnsupportedDeclarationError
                    if state.get("enabled") is False:
                        # /hooks disabling is an explicit host choice, not a
                        # reason to tell the user to grant trust again.
                        found.append((hook, "disabled"))
                        continue
                    current = trusted_hash(event, group, handler, windows=os.name == "nt")
                    saved = state.get("trusted_hash")
                    if saved is not None and not isinstance(saved, str):
                        raise UnsupportedDeclarationError
                    found.append((hook, "trusted" if saved == current else "untrusted"))
                except UnsupportedDeclarationError:
                    unknown = True
    return found, unknown


def _trust_state(home: Path, config: dict, manifest: dict) -> str:
    """Return trusted/untrusted/unverified, or no-data for no applicable hooks."""
    found, unknown = _hook_states(home, config, manifest)
    if any(state == "untrusted" for _, state in found):
        return "untrusted"
    if unknown:
        return "unverified"
    if not found:
        raise NoDataError
    return "trusted"


def read_config(home: Path) -> dict:
    """Read the Codex settings as bounded TOML data."""
    try:
        return tomllib.loads(read_bounded(home / "config.toml", _MAX_CONFIG_BYTES).decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise NoDataError from exc


def trusted_adapter_hooks(home: Path, config: dict) -> frozenset[AdapterHook]:
    """Read the registered, enabled adapter scripts Codex is allowed to execute."""
    manifest_path = home / "hooks.json"
    signature = file_signature(manifest_path)
    try:
        manifest = json.loads(read_bounded(manifest_path, _MAX_CONFIG_BYTES))
    except (ValueError, UnicodeError) as exc:
        raise NoDataError from exc
    if not isinstance(manifest, dict):
        raise NoDataError
    hooks, _ = _hook_states(home, config, manifest)
    if file_signature(manifest_path) != signature:
        raise NoDataError
    return frozenset(hook for hook, state in hooks if hook is not None and state == "trusted")


class CodexTrustDetector:
    """E16 is listed on demand only (no session shows it), so it only runs on ``fresh=1``."""

    name = "codex_trust"
    catalog_ids = ("codex_untrusted",)
    timing = frozenset({"demand"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def __init__(self) -> None:
        self._cache: tuple[object, float, tuple[str, str]] | None = None

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        return Scope(prefixes=("codex_untrusted:",))

    def _inspect(self) -> tuple[str, str]:
        home = codex_home()
        config_path, manifest_path = home / "config.toml", home / "hooks.json"
        receipt = home / "hooks" / OBSERVER_DIRNAME / RECEIPT_NAME

        def signatures() -> tuple[tuple, ...]:
            return file_signature(config_path), file_signature(manifest_path), managed_paths.signature(home, receipt)

        before = signatures()
        # A linked receipt may change without its link changing, so inspect it afresh.
        identity = (str(home), before) if before[-1][0] in {"absent", "present"} else None
        now = time.monotonic()
        if self._cache is not None and self._cache[0] == identity and now - self._cache[1] < _CACHE_SECONDS:
            return self._cache[2]
        config = read_config(home)
        try:
            raw = read_bounded(manifest_path, _MAX_CONFIG_BYTES)
            manifest = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise NoDataError from exc
        if not isinstance(manifest, dict):
            raise NoDataError
        state = _trust_state(home, config, manifest)
        if before != signatures():
            raise NoDataError
        digest = hashlib.sha256(str(manifest_path).encode() + b"\0" + raw).hexdigest()[:8]
        result = state, f"codex_untrusted:{digest}"
        self._cache = (identity, now, result) if identity is not None else None
        return result

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        state, key = await asyncio.to_thread(self._inspect)
        if state == "trusted":
            return []
        if state == "unverified":
            existing, _ = await ctx.repo.list_notices(
                statuses=("active", "snoozed"), catalog_ids=self.catalog_ids,
            )
            if any(not row.variant for row in existing):
                raise NoDataError  # weak evidence cannot downgrade a confirmed issue
            if await _codex_hooks_arrived(ctx.repo.db_url, since=ctx.now - timedelta(days=7), until=ctx.now):
                raise NoDataError  # event arrival does not prove all hooks are trusted
        return [Finding(catalog_id="codex_untrusted", key=key,
                        variant="unverified" if state == "unverified" else "")]


async def _codex_hooks_arrived(db_url: str, *, since: datetime, until: datetime) -> bool:
    """Whether a Codex session's hook was handled in this window: a tool call it
    recorded, or another session event of it stored.

    Direct SQL keeps this bounded even when other hosts dominate; taking the latest
    N rows can give a false absence. Tool calls are activity rows (their events are
    not stored); the stored ``cc.`` events cover the rest and tool events of before.
    """
    codex_agents = select(AgentModel.id).where(AgentModel.harness == "codex")
    tool_call = select(AgentActivityModel.id).where(
        AgentActivityModel.agent_id.in_(codex_agents),
        AgentActivityModel.timestamp >= since, AgentActivityModel.timestamp <= until,
    )
    session_event = select(EventModel.id).where(
        EventModel.timestamp >= since,
        EventModel.timestamp <= until,
        or_(
            EventModel.data["harness"].as_string() == "codex",
            exists(select(AgentModel.id).where(
                AgentModel.harness == "codex",
                AgentModel.session_id == EventModel.data["session_id"].as_string(),
                EventModel.source == "session:" + AgentModel.session_id,
            )),
        ),
        EventModel.type.startswith("cc.", autoescape=True),
    )
    async with get_session(db_url) as session:
        for probe in (tool_call, session_event):
            if await session.scalar(probe.limit(1)) is not None:
                return True
    return False
