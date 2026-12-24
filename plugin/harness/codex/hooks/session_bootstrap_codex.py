#!/usr/bin/env python3
"""Emit the Codex SessionStart context using the native JSON hook protocol.

This adapter deliberately has no Claude configuration or path dependency.  The
host-facing stdout is always one JSON document; diagnostics stay on stderr.

A main session's start carries the team's direction memories after the status
line. Codex runs SessionStart again after a compaction (source=compact), so the
section returns with every new context; a resume gets it again only if it changed
or never arrived. The session record (user_notice) says what reached the context;
the prompt hook delivers what a start still owes (docs/session-brief-slim-design.md §10).

The service answers the session's other events itself, so this start also tells it that the
session is there, and writes down what only a process of the session knows (session_facts).
It never starts the service.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

_MAX_RESPONSE_BYTES = 65_536
_HTTP_TIMEOUT_SECONDS = 1.5


def _sibling(name: str):
    """The module ``name`` next to this file; raises when it cannot load."""
    module = sys.modules.get(name)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"{name} is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return sys.modules.setdefault(name, module)


def _hook_core():
    """The Codex adapter's own copy of the shared core; None when it cannot load."""
    try:
        return _sibling("hook_core")
    except Exception:  # noqa: BLE001 - a core that cannot load is a missing core
        return None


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
        # Never show a child session the management hints.
        return _sibling("tool_catalog_codex").render_catalog(
            payload, audience="subagent" if _is_child(payload) else "main",
            language=language or _notice_language(payload.get("cwd", "")),
        )
    except Exception:
        return ""


def _is_child(payload: dict) -> bool:
    """Some hosts also run SessionStart for a child session, and then say so."""
    return bool(payload.get("agent_id") or payload.get("agent_type"))


def _user_notice():
    return _sibling("user_notice")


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


def _codex_process() -> tuple[int, float]:
    """The Codex process that runs this hook and when it started, epoch seconds; (0, 0.0) when not found.

    It is this process's parent, or the one above where a shell stays around the command line.
    """
    pid = os.getppid()
    try:
        for _ in range(2):
            # In UTC and English, whatever the session's own: "812 Thu Dec 24 09:43:43 2026 /bin/zsh".
            said = subprocess.run(["ps", "-o", "ppid=", "-o", "lstart=", "-o", "comm=", "-p", str(pid)],
                                  env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}, capture_output=True, text=True,
                                  timeout=1).stdout
            above, *started, program = said.split(None, 6)
            # The names the service knows it by (aiteam.api.session_presence.codex_host_process).
            name = os.path.basename(program.strip())
            if name == "codex" or name.startswith("codex-"):
                at = datetime.strptime(" ".join(started), "%a %b %d %H:%M:%S %Y")
                return pid, at.replace(tzinfo=UTC).timestamp()
            pid = int(above)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"[aiteam-codex-bootstrap] host process not found: {type(error).__name__}", file=sys.stderr)
    return 0, 0.0


def _save_session_facts(notice, session_id: str) -> None:
    """Leave the service what only a process of this session knows (session_facts); never raises."""
    if not session_id:
        return
    try:
        shared = _sibling("session_facts")
        pid, started = _codex_process()
        shared.save(notice.os_data_dir(), None, session_id, shared.SessionFacts(
            language=notice.system_language() or "", host_pid=pid, host_started=started,
            config_dir=notice._reported_codex_home(), launch_id=_sibling("codex_observation").launch_marker()))
    except Exception as error:  # noqa: BLE001 - the start must go out; the service then uses the defaults
        print(f"[aiteam-codex-bootstrap] session facts not saved: {type(error).__name__}", file=sys.stderr)


@contextmanager
def _reporting(notice, payload: dict) -> Iterator[None]:
    """Tell the service of this start while the block asks it for what the start says.

    The event is the one ``send_event_codex.py`` sends for its own registration, which may be there
    too: the service keeps one row per thread, and a start's second report changes nothing in it.
    """
    seen = {"hook_event_name": "SessionStart", "source_observed_at": datetime.now(UTC).isoformat(),
            "codex_parent_pid": os.getppid()}

    def tell() -> None:
        try:
            core, observation = _sibling("hook_core"), _sibling("codex_observation")
            event = observation.enrich_payload({**payload, **seen}, core=core)
            core.post_event(event, notice.api_url(), extra_essential_fields=frozenset(observation.IDENTITY_FIELDS))
        except Exception as error:  # noqa: BLE001 - the start must go out
            print(f"[aiteam-codex-bootstrap] start not reported: {type(error).__name__}", file=sys.stderr)

    reporting = threading.Thread(target=tell)
    reporting.start()
    try:
        yield
    finally:
        reporting.join()


def _read_payload() -> dict:
    """What Codex says of the start; {} when it cannot be read."""
    try:
        # The host writes UTF-8, whatever the locale's code page.
        raw = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8").read(65_536)
        value = json.loads(raw) if raw.strip() else {}
        return value if isinstance(value, dict) else {}
    except Exception as error:
        print(f"[aiteam-codex-bootstrap] input ignored: {type(error).__name__}", file=sys.stderr)
        return {}


def _say_start(notice, payload: dict, session_id: str, source: str, opening) -> None:
    """The start of a main session: its notices, its direction memories and the tool index."""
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


def main() -> None:
    payload = _read_payload()
    try:
        notice = _user_notice()
        source = payload.get("source") or "startup"
        source = source if isinstance(source, str) else "startup"
        if _is_child(payload):
            # A child session: no notices, no record, no memories (it never gets them).
            with _reporting(notice, payload):
                notice.emit("codex", "SessionStart",
                            model_text=_compose(_context(payload), "", _tool_index(payload), ""))
            return
        gated = _data_dir_missing(notice, payload, source) or _data_dir_migrating(notice, payload, source)
        if gated is not None:
            notice.emit("codex", "SessionStart", user_text=gated[0], model_text=gated[1])
            return
        session_id = str(payload.get("session_id") or "")
        # On record before any request: what this start owes, should the host kill it.
        opening = notice.begin_start("codex", session_id, source)
        _save_session_facts(notice, session_id)
        with _reporting(notice, payload):
            _say_start(notice, payload, session_id, source, opening)
    except Exception as error:
        print(f"[aiteam-codex-bootstrap] output failed: {type(error).__name__}", file=sys.stderr)


if __name__ == "__main__":
    # Like every hook with a thread. Without the core the interpreter ends it: the thread is joined by then.
    if (_core := _hook_core()) is None:
        main()
    else:
        _core.run_and_exit(main)
