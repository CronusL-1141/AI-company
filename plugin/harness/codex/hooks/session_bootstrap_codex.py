#!/usr/bin/env python3
"""Emit the Codex SessionStart context using the native JSON hook protocol.

This adapter deliberately has no Claude configuration or path dependency.  The
host-facing stdout is always one JSON document; diagnostics stay on stderr.

A main session's start carries the team's direction memories after the status
line. Codex runs SessionStart again after a compaction (source=compact), so the
section returns with every new context; a resume gets it again only if it changed
or never arrived. The session record (user_notice) says what reached the context;
the prompt hook delivers what a start still owes (docs/session-brief-slim-design.md §10).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path

_MAX_RESPONSE_BYTES = 65_536
_HTTP_TIMEOUT_SECONDS = 1.5


@lru_cache(maxsize=1)
def _hook_core():
    """The Codex adapter's own copy of the shared core; None when it cannot load."""
    try:
        spec = importlib.util.spec_from_file_location(
            "_aiteam_codex_hook_core", Path(__file__).with_name("hook_core.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - a core that cannot load is a missing core
        return None
    return module


def _api_url() -> str:
    value = os.environ.get("AITEAM_API_URL")
    if value:
        return value.rstrip("/")
    # The port and the address come from the Codex adapter's own copy of the shared
    # core (I30, I30b): it follows the OS dynamic port and spells no location itself.
    # Without the core nothing can be located: "" fails like an unreachable API.
    core = _hook_core()
    return "" if core is None else core._get_api_url()


def _get(path: str, *, cwd: str = "") -> dict | None:
    try:
        request = urllib.request.Request(f"{_api_url()}{path}", method="GET")
        core, timeout = _hook_core(), _HTTP_TIMEOUT_SECONDS
        with (urllib.request.urlopen(request, timeout=timeout) if core is None
              else core.open_api(request, timeout)) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            return None
        document = json.loads(raw)
        return document if isinstance(document, dict) else None
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        return None


_CONTEXT = {
    True: "[AI Team OS] Codex 适配已加载；OS API 可达。",
    False: "[AI Team OS] Codex 适配已加载；启动检查时 OS API 尚未就绪，请以 MCP 连接结果为准。",
}


def _context(payload: dict) -> str:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    health = _get("/api/health", cwd=cwd)
    if health is None:
        print("[aiteam-codex-bootstrap] api_unreachable", file=sys.stderr)
        return _CONTEXT[False]
    return _CONTEXT[True]


def _compose(context: str, memories: str, catalog: str, note: str) -> str:
    if memories:
        context += "\n\n" + memories
    if catalog:
        context += "\n\n" + catalog
    if note:
        context += "\n" + note
    return context


# The direction-memory section of a main session. Not "inherited by dispatched
# agents": a Codex sub-session does not receive it.
MEMORY_HEADER = "=== 方向记忆（团队共享·必须遵守） ==="
# What OS says once a prompt brings an owed start: the start said the API was not ready yet.
READY = _CONTEXT[True]


def _locate(notice, payload: dict, pending, reason: str, explicit: str, timeout: float) -> tuple[str | None, str]:
    """The project whose memories this session reads ("" for an unregistered directory) and R's result.

    An explicit project is used as given; otherwise the ledger's answer names it.
    When the ledger answered 404 or failed, /api/context/resolve; when it refused,
    nothing more is asked. The API's own directory lookup is a cache filled at its
    start (task 68d75192), so a registered project is always read by its id.
    """
    if explicit:
        return explicit, notice.FETCHED
    if pending is not None:
        return pending.project_id, notice.FETCHED
    if reason == "unreachable":
        return None, notice.NOT_TRIED
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    request = urllib.request.Request(
        f"{notice.api_url()}/api/context/resolve", data=json.dumps({"cwd": cwd, "auto_create": False}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with notice.open_api(request, timeout) as response:
            document = json.loads(response.read(_MAX_RESPONSE_BYTES))
        project_id = document.get("project_id") if isinstance(document, dict) else None
        if isinstance(project_id, str):
            return project_id, notice.FETCHED
        return None, notice.ERROR
    except Exception as error:
        return None, notice.outcome(notice.failure_reason(error))


def direction_memories(notice, payload: dict, pending, reason: str, *, explicit: str = "",
                       timeout: float = _HTTP_TIMEOUT_SECONDS) -> tuple[list | None, str, str]:
    """The direction-memory section as it renders now (None: not fetched), R's result and M's.

    ``pending`` and ``reason`` are what the ledger request came to (fetch_ledger).
    Asked once the API placed this session, a memories 404 is an API without them: an empty section.
    Both requests go where the ledger's went (``notice.api_url()``).
    """
    project_id, located = _locate(notice, payload, pending, reason, explicit, timeout)
    core = notice._core()
    if project_id is None or core is None:
        return None, located, notice.NOT_TRIED
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    items, error = core.fetch_direction_memories(
        notice.api_url(), project_id=project_id, project_dir="" if project_id else cwd, timeout=timeout,
    )
    if error is not None:
        result = notice.outcome(notice.failure_reason(error), not_found_ok=True)
        if result != notice.FETCHED:
            return None, located, result
    return core.render_direction_memories(items or [], header=MEMORY_HEADER), located, notice.FETCHED


def memory_text(notice, send: str, lines: list | None) -> str:
    """The text of what ``decide`` sends of the memory section ("" for nothing)."""
    if not send:
        return ""
    if send == notice.WHOLE:
        return "\n".join(lines or []).rstrip("\n")
    return "\n".join(notice._core().render_memory_resend(lines, header=MEMORY_HEADER,
                                                          changed=send == notice.CHANGED)).rstrip("\n")


def _tool_index(payload: dict, language: str = "") -> str:
    try:
        spec = importlib.util.spec_from_file_location(
            "_aiteam_codex_tool_catalog", Path(__file__).with_name("tool_catalog_codex.py")
        )
        if spec is None or spec.loader is None:
            return ""
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # Some hosts also identify child sessions at SessionStart. Never show
        # their management hints when that identity is present.
        audience = "subagent" if payload.get("agent_type") or payload.get("agent_id") else "main"
        return module.render_catalog(
            payload, audience=audience, language=language or _notice_language(payload.get("cwd", "")),
        )
    except Exception:
        return ""


@lru_cache(maxsize=1)
def _user_notice():
    """Load the byte-identical shared core from this installed hook directory."""
    if "user_notice" in sys.modules:
        return sys.modules["user_notice"]
    spec = importlib.util.spec_from_file_location("user_notice", Path(__file__).with_name("user_notice.py"))
    if spec is None or spec.loader is None:
        raise ImportError("user_notice is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules["user_notice"] = module
    spec.loader.exec_module(module)
    return module


def _notice_language(cwd: str = "") -> str:
    return _user_notice().resolve_language_local("codex", cwd)


def _api_down_notice(notice, payload: dict, source: str) -> tuple[str, str]:
    # E02/E06 belong to the other host's installer/main chain. Codex has E24
    # (a start that launched Codex: its MCP server is bringing the API up) and E01.
    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or os.getcwd())
    if source in notice.STARTING_SOURCES:
        # The first prompt runs in the same turn and may have said E01 already.
        if notice.seen_local("codex", session_id, "api_down", events={"UserPromptSubmit"}):
            return "", ""
        got = notice.claim_local(
            "api_starting", {}, host="codex", session_id=session_id, cwd=cwd,
            event=f"SessionStart:{source}", key="api_starting", reliable=source == "startup",
        )
        return got or ("", "")
    got = notice.claim_local(
        "api_down", {}, host="codex", session_id=session_id, cwd=cwd, event=f"SessionStart:{source}",
        key="api_down", reliable=source == "startup",
    )
    notice.mark_api_down("codex")
    return got or ("", "")


def _data_dir_missing(notice, payload: dict, source: str) -> tuple[str, str] | None:
    """data_dir_missing when this adapter is installed (its receipt is here) but no data directory exists.

    Nothing is created and nothing can be recorded, so it shows on every start
    (docs/config-dir-compat-design.md §5.3). None when the data directory is fine.
    """
    if getattr(notice, "STATE_DIR_OVERRIDE", ""):
        return None
    core = notice._core()
    if core is None or not Path(__file__).with_name(".aiteam-codex-install.json").is_file():
        return None
    resolution = core.resolve_data_dir()
    if resolution.mode != "missing":
        return None
    found = next((c for c in resolution.evidence if c.state == "database"), None)
    params = {"target": str(resolution.path), "found": str(Path(found.path) / core.DB_NAME) if found else ""}
    got = notice.claim_local(
        "data_dir_missing", params, host="codex", session_id=str(payload.get("session_id") or ""),
        cwd=str(payload.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key="data_dir_missing", variant="found" if found else "", reliable=source == "startup",
    )
    return got or ("", "")


def _data_dir_migrating(notice, payload: dict, source: str) -> tuple[str, str] | None:
    """data_dir_migrating: a migration holds the data directory; no API call, the start stays owed."""
    core = notice._core()
    lock = core.migration_lock() if core is not None else None
    if lock is None:
        return None
    session_id = str(payload.get("session_id") or "")
    notice.begin_start("codex", session_id, source, take_busy=False)
    got = notice.claim_local(
        "data_dir_migrating", core.migration_notice_params(lock), host="codex", session_id=session_id,
        cwd=str(payload.get("cwd") or os.getcwd()), event=f"SessionStart:{source}",
        key="data_dir_migrating", reliable=source == "startup",
    )
    return got or ("", "")


def main() -> None:
    payload: dict = {}
    try:
        # The host writes UTF-8, whatever the locale's code page.
        raw = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8").read(65_536)
        if raw.strip():
            value = json.loads(raw)
            if isinstance(value, dict):
                payload = value
    except Exception as error:
        print(f"[aiteam-codex-bootstrap] input ignored: {type(error).__name__}", file=sys.stderr)

    try:
        notice = _user_notice()
        source = payload.get("source") or "startup"
        source = source if isinstance(source, str) else "startup"
        if payload.get("agent_id") or payload.get("agent_type"):
            # A child session: no notices, no record, no memories (it never gets them).
            notice.emit("codex", "SessionStart", model_text=_compose(_context(payload), "", _tool_index(payload), ""))
            return
        gated = _data_dir_missing(notice, payload, source) or _data_dir_migrating(notice, payload, source)
        if gated is not None:
            notice.emit("codex", "SessionStart", user_text=gated[0], model_text=gated[1])
            return
        session_id = str(payload.get("session_id") or "")
        # On record before any request: what this start owes, should the host kill it.
        opening = notice.begin_start("codex", session_id, source)
        pending, reason = notice.fetch_ledger("codex", "SessionStart", source, payload,
                                              reader="leader-codex", timeout=2.0)
        if reason == notice.CONTRACT_REFUSED:
            notice.emit_contract_refusal("codex", "SessionStart", payload, opening, pending,
                                         source=source, model_text=_tool_index(payload))
            return
        lines, located, memories = direction_memories(notice, payload, pending, reason)
        line, note, delivery_ids = "", "", []
        if pending is not None:
            line, note, delivery_ids = pending.user_text, pending.model_text, pending.delivery_ids
        elif reason == "unreachable":
            line, note = _api_down_notice(notice, payload, source)
        got = notice.Fetched.of(reason, start_source=source, pending=pending, located=located,
                                memories=memories, memory_lines=lines)
        plan = notice.decide("codex", source, opening, got,
                             gen_same=notice.same_context("codex", session_id, opening))
        catalog = _tool_index(payload, pending.language if pending is not None else "")
        context = _compose(_context(payload), memory_text(notice, plan.send, lines), catalog, note)
        emitted = notice.emit("codex", "SessionStart", user_text=line, model_text=context,
                              delivery_ids=delivery_ids)
        notice.finish("codex", session_id, notice.settle("codex", source, opening, got, plan,
                                                         delivered=emitted.delivered))
    except Exception as error:
        print(f"[aiteam-codex-bootstrap] output failed: {type(error).__name__}", file=sys.stderr)


if __name__ == "__main__":
    main()
