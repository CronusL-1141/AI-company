#!/usr/bin/env python3
"""AI Team OS — Claude Code Hook event sender.

Executed when a CC hook fires; forwards events to the OS API.
Usage: python -m aiteam.hooks.send_event <EventType> (reads JSON from stdin)

Note: This script uses only Python standard library, no third-party packages,
since it may be called directly by CC in any Python environment.
"""

import glob
import importlib.util
import json
import os
import sys
import urllib.error
import urllib.request


def _load_sibling(name: str, degraded: str):
    """Load <name>.py from next to this file, once per process; None if it cannot load.

    The caller then goes on without it, so a failure is said once on stderr with
    what that costs (``degraded``): silence would read as "nothing to record" or
    "nothing configured".
    """
    module = sys.modules.get(name)
    if module is not None:
        return module
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
    if not os.path.isfile(path):
        sys.stderr.write(f"[aiteam-hook] {name}.py missing: {degraded}\n")
        return None
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    except Exception as e:
        sys.modules.pop(name, None)
        sys.stderr.write(f"[aiteam-hook] {name}.py failed to load ({type(e).__name__}: {e}): {degraded}\n")
        return None


# Where things are (the OS data directory, the Claude Code config folder, the API's
# address) comes from the path section of hook_core.py, the one place those are
# spelled (I30, I30b). Only these five names are taken from it; the payload handling
# below stays a verbatim copy of hook_core's blocks
# (tests/unit/hooks/test_hook_core_equivalence.py).
_core = _load_sibling("hook_core", "default API URL, no team name")
if _core is not None:
    DataDirMissing, api_port_file, cc_config_dir = _core.DataDirMissing, _core.api_port_file, _core.cc_config_dir
    DEFAULT_API_PORT, api_url_for = _core.DEFAULT_API_PORT, _core.api_url_for
else:
    DataDirMissing = FileNotFoundError
    DEFAULT_API_PORT = 8000

    def _unlocated():
        raise FileNotFoundError("hook_core.py unavailable: nothing can be located")

    api_port_file = cc_config_dir = _unlocated

    def api_url_for(port: int) -> str:
        """hook_core's default address, pinned to it by value (test_hook_core_equivalence)."""
        return f"http://127.0.0.1:{port}"


def _get_api_url() -> str:
    """Return current API URL. AITEAM_API_URL env var takes highest priority."""
    env_url = os.environ.get("AITEAM_API_URL")
    if env_url:
        return env_url
    try:
        port = int(api_port_file().read_text().strip())
    except (DataDirMissing, OSError, ValueError):
        port = DEFAULT_API_PORT
    return api_url_for(port)


API_URL = _get_api_url()

# ---------------------------------------------------------------------------
# Inert-tool early exit (cost guard for the `*` PreToolUse/PostToolUse matcher)
# ---------------------------------------------------------------------------
# send_event is registered at matcher "*" on purpose: the OS keys agent liveness,
# IDLE→BUSY self-heal, project-binding heal and per-tool activity spans off tool
# events, so narrowing the matcher blinds the observability layer (2026-07 "队死
# 人活" incident). The cost guard is therefore *inside* the hook: tool calls the
# OS provably ignores are dropped before the HTTP POST.
#
# Two rules that must not be broken when editing this set:
#   1. NEVER add a tool the OS reacts to — Read/Edit/Write/Bash are hook_translator
#      _INTENT_TOOLS; Agent/Workflow drive team + workflow ingestion; mcp__* calls
#      carry the OS's own writes. Dropping any of them regresses observability.
#   2. The drop is SYMMETRIC (PreToolUse, PostToolUse and PostToolUseFailure, the
#      one CC sends instead of PostToolUse when the call failed or was interrupted).
#      Dropping only the Pre half would leave a failure with no start to close, which
#      the server then places as an orphan row of its own; dropping only a closing
#      half would strand the PreToolUse span in status="running" forever.
_INERT_TOOLS = frozenset({
    "TodoWrite",        # local checklist bookkeeping, never consumed by the OS
    "ToolSearch",       # deferred-tool schema lookup
    "BashOutput",       # polling a background shell started by an earlier Bash
    "KillShell",
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
})
_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def _is_inert(event_name: str, payload: dict) -> bool:
    """True when this tool event carries no signal the OS consumes."""
    return event_name in _TOOL_EVENTS and payload.get("tool_name", "") in _INERT_TOOLS


# Large field truncation limit (prevent timeouts from oversized SubagentStop payloads)
MAX_FIELD_LEN = 500
MAX_PAYLOAD_BYTES = 32_768  # Overall payload limit 32KB; exceeding drops non-essential fields
# Raising it can void the connect_failed guarantee: see the size note in hook_delivery.py.
LARGE_FIELDS = {"last_assistant_message", "agent_transcript_path", "transcript_path"}
# Fields that must be preserved (not dropped even if payload exceeds limit)
ESSENTIAL_FIELDS = {
    "hook_event_name",
    "session_id",
    "tool_name",
    "tool_input",
    "cc_team_name",
    # 路径字段短（LARGE_FIELDS 已截 500 字符）且承载 wf_id 提取——超限剥离会
    # 让 SubagentStop 丢失 wf_id、per-run 建队/迁移失败（2026-07-07 D1 实录）
    "transcript_path",
    "agent_transcript_path",
    # cwd 同样短，且是**唯一**能反查主会话 transcript 的兜底键：
    # leader_usage.locate_main_transcript 在路径不可用时走 <slug(cwd)>/<session_id>.jsonl，
    # 而那条兜底的 docstring 写明兜的就是"超大载荷被剥离到必留字段"这一档——
    # cwd 不在必留里，兜底就在它专为之而生的场景里必然失效（2026-08-03 排查发现）。
    # 项目归属匹配（_resolve_project_id_by_cwd）也吃同一个键。
    "cwd",
    # PostCompact 的两个字段：压缩摘要动辄几万字，整体载荷必然超 32KB 闸，
    # 于是 trigger 与摘要长度双双被剥掉，落库成 {trigger:"", summary_chars:0}
    # ——生产实测就是这条形状。摘要正文本来就刻意不存，改为在 hook 侧算好长度
    # 再把正文扔掉（见 _trim_payload），长度与 trigger 一起进必留字段。
    "trigger",
    "compact_summary_chars",
    # Redelivery identity: the server deduplicates tool events on
    # (session_id, hook_event_name, tool_use_id), and a stripped body without the
    # id can never be recognised as a repeat.
    "tool_use_id",
    # Subagent attribution: without agent_id a stripped subagent tool event is
    # attributed to the session leader.
    "agent_id",
    "agent_type",
    # PostToolUseFailure's whole message: why the call failed, whether it was
    # interrupted, and how long it ran (which places a failure whose start never
    # arrived). Its tool_response can be large enough to trip the size gate, and a
    # stripped failure without these closes the row as a bare "failed".
    "error",
    "is_interrupt",
    "duration_ms",
}


def _trim_payload(payload: dict) -> dict:
    """Truncate oversized fields to prevent HTTP timeouts.

    Two-level protection:
    1. Known large fields truncated to MAX_FIELD_LEN (500 chars)
    2. If overall exceeds 50KB, all string fields truncated to 200 chars
    """
    trimmed = {}
    for k, v in payload.items():
        if k == "compact_summary":
            # Measure here and drop the body: the OS deliberately never stores the
            # summary text (it is back in the model's context after the compact),
            # so shipping tens of KB over HTTP only serves to trip the size gate
            # and lose the one number we actually wanted.
            trimmed["compact_summary_chars"] = len(v) if isinstance(v, str) else 0
            continue
        if k in LARGE_FIELDS:
            if isinstance(v, str) and len(v) > MAX_FIELD_LEN:
                trimmed[k] = v[:MAX_FIELD_LEN] + "...(truncated)"
            elif isinstance(v, dict):
                trimmed[k] = str(v)[:MAX_FIELD_LEN] + "...(truncated)"
            else:
                trimmed[k] = v
        elif k == "tool_response" and isinstance(v, dict):
            # Truncate tool output but preserve structure
            tr = {}
            for rk, rv in v.items():
                if isinstance(rv, str) and len(rv) > MAX_FIELD_LEN:
                    tr[rk] = rv[:MAX_FIELD_LEN] + "...(truncated)"
                else:
                    tr[rk] = rv
            trimmed[k] = tr
        else:
            trimmed[k] = v

    # Overall size check: if exceeds 50KB, truncate all string fields recursively
    payload_str = json.dumps(trimmed)
    if len(payload_str) > 50_000:
        for k, v in trimmed.items():
            if isinstance(v, str) and len(v) > 200:
                trimmed[k] = v[:200] + "...(truncated)"

    return trimmed


# The API refuses a body over this with 413 (aiteam/api/middleware.py _MAX_BODY_BYTES;
# tests/unit/hooks/test_hook_core_equivalence.py pins the two together). Stripping to
# ESSENTIAL_FIELDS does not bound a body: tool_input is essential and passes whole, so a
# large Write can still be refused - and then the start it closes stays "running".
MAX_BODY_BYTES = 2 * 1024 * 1024
FIT_MARGIN_BYTES = 4096    # a fitted body aims this far under the limit
HEAD_BYTES = 2048          # how much of a replaced field's serialized text its placeholder keeps
# Kept as they are when a body is fitted: the keys that pair an event with its start and
# attribute it, the failure's flags and reason, and the strip markers.
UNCUT_FIELDS = frozenset({
    "hook_event_name", "session_id", "tool_use_id", "tool_name", "agent_id", "agent_type",
    "cwd", "cc_team_name", "transcript_path", "agent_transcript_path", "trigger",
    "is_interrupt", "duration_ms", "error", "_stripped", "_original_size",
})
# What is sent when the kept fields alone are over the limit: enough to close the activity.
SKELETON_FIELDS = (
    "hook_event_name", "session_id", "tool_use_id", "tool_name", "agent_id", "agent_type",
    "is_interrupt", "duration_ms", "error", "_stripped", "_original_size",
)


def _replace_by_stub(holder: dict, key: object, text: str, size: int, now: int | None = None) -> int:
    """Put a placeholder for ``holder[key]`` (serialized as ``text``, ``now`` bytes at present)
    when that saves bytes; the body's new size."""
    stub = {"_truncated": True, "bytes": len(text), "head": text[:HEAD_BYTES]}
    saved = (len(text) if now is None else now) - len(json.dumps(stub))
    if saved <= 0:
        return size
    holder[key] = stub
    return size - saved


def _fit_body(body: dict, event_name: str) -> bytes | None:
    """``body`` serialized, fitted under MAX_BODY_BYTES; None when not even the skeleton fits.

    A body within the limit comes back byte for byte. ``body`` has been through
    _trim_payload, whose 50KB step already cut every top-level string to 200
    characters, so the bulk can only sit in a container. Fields outside UNCUT_FIELDS
    are taken largest first: inside a dict (tool_input, tool_response) the largest
    sub-fields are replaced by a placeholder ({"_truncated", "bytes", "head"}) and the
    small ones (file_path, command) stay; only when that is not enough does the whole
    field go. Each top-level and second-level field is serialized once and the total
    is kept by subtracting what each placeholder saves, until the body is
    FIT_MARGIN_BYTES under the limit. If the kept fields alone are over it, the
    SKELETON_FIELDS are sent instead, so the activity can still be closed.
    """
    data = json.dumps(body).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        return data
    sys.stderr.write(
        f"[aiteam-hook] {event_name}: body over the API limit "
        f"({len(data)} bytes > {MAX_BODY_BYTES}), largest fields cut\n"
    )
    target = MAX_BODY_BYTES - FIT_MARGIN_BYTES
    fitted, size = dict(body), len(data)
    texts = {key: json.dumps(value) for key, value in fitted.items() if key not in UNCUT_FIELDS}
    for key in sorted(texts, key=lambda k: len(texts[k]), reverse=True):
        if size <= target:
            break
        if isinstance(fitted[key], dict):
            inner, before = dict(fitted[key]), size
            subtexts = {sub: json.dumps(value) for sub, value in inner.items()}
            for sub in sorted(subtexts, key=lambda k: len(subtexts[k]), reverse=True):
                if size <= target:
                    break
                size = _replace_by_stub(inner, sub, subtexts[sub], size)
            fitted[key] = inner
            if size > target:
                size = _replace_by_stub(fitted, key, texts[key], size, len(texts[key]) - (before - size))
        else:
            size = _replace_by_stub(fitted, key, texts[key], size)
    data = json.dumps(fitted).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        return data
    data = json.dumps({key: fitted[key] for key in SKELETON_FIELDS if key in fitted}).encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        sys.stderr.write(f"[aiteam-hook] {event_name}: the kept fields alone are over the limit, skeleton sent\n")
        return data
    sys.stderr.write(f"[aiteam-hook] {event_name}: even the skeleton is over the limit, event dropped\n")
    return None


def _resolve_cc_team_name(session_id: str) -> str | None:
    """Look up the CC team owned by this session (leadSessionId is authoritative).

    leadSessionId is written by CC itself into teams/<dir>/config.json in its
    config folder (CLAUDE_CONFIG_DIR, else the default), so it is the only
    same-source key linking a hook payload to a CC team.

    The previous "strategy 1" matched payload.agent_type (a *template* name such as
    testing-bug-fixer) against config members[].name (the *dispatch-time custom*
    member name): different sources, so it almost never matched — and when it did
    match by coincidence it attributed the event to another session's team, which is
    worse than a miss. Removed (2026-07-27 batch 3 wrong-object fixes).

    Uses only standard library; silently handles all exceptions.
    """
    if not session_id:
        return None
    try:
        teams_dir = glob.escape(str(cc_config_dir() / "teams"))
        config_files = glob.glob(os.path.join(teams_dir, "*", "config.json"))
    except OSError:
        return None

    for config_path in config_files:
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
            if config.get("leadSessionId") == session_id:
                return config.get("name")
        except (json.JSONDecodeError, OSError, KeyError):
            continue

    return None


def main() -> None:
    # Force UTF-8 output on Windows (default is gbk, causes garbled Chinese)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    try:
        # On Windows stdin defaults to GBK; CC sends UTF-8, so force buffer read
        raw = sys.stdin.buffer.read().decode("utf-8")
        if not raw.strip():
            return

        payload = json.loads(raw)

        # CC hook payload doesn't include event type name; inject via CLI arg
        if len(sys.argv) > 1 and "hook_event_name" not in payload:
            payload["hook_event_name"] = sys.argv[1]

        event_name = payload.get("hook_event_name", "")

        # Cost guard for the "*" tool matcher — drop events the OS ignores.
        if _is_inert(event_name, payload):
            return

        # SubagentStart/SubagentStop: inject CC team name
        if event_name in ("SubagentStart", "SubagentStop") and "cc_team_name" not in payload:
            cc_team = _resolve_cc_team_name(payload.get("session_id", ""))
            if cc_team:
                payload["cc_team_name"] = cc_team

        # Inject cwd for project matching (hook_translator needs this)
        if "cwd" not in payload:
            payload["cwd"] = os.getcwd()

        # Truncate large fields
        payload = _trim_payload(payload)

        # Overall payload size check: if exceeds limit, keep only essential fields
        data = json.dumps(payload).encode("utf-8")
        if len(data) > MAX_PAYLOAD_BYTES:
            stripped = {k: v for k, v in payload.items() if k in ESSENTIAL_FIELDS}
            stripped["_stripped"] = True
            stripped["_original_size"] = len(data)
            event_name = sys.argv[1] if len(sys.argv) > 1 else "unknown"
            sys.stderr.write(
                f"[aiteam-hook] {event_name}: payload too large "
                f"({len(data)} bytes > {MAX_PAYLOAD_BYTES}), stripped to essentials\n"
            )
            data = _fit_body(stripped, event_name)
            if data is None:
                return
        # The fallback POST below records nothing, hence the stderr line when it is taken:
        # otherwise "no failed POSTs in the ledger" could mean "recording never ran".
        delivery = _load_sibling("hook_delivery", "plain POST, failures are not recorded")
        if delivery is not None:
            # Classified, and recorded in the local delivery ledger on failure.
            delivery.post_body(
                data, API_URL, payload.get("hook_event_name") or "unknown",
                session_id=payload.get("session_id") or "",
                tool_use_id=payload.get("tool_use_id") or "",
            )
            return

        # Fallback for an install that lacks hook_delivery.py: the original
        # unclassified POST, so events keep flowing.
        req = urllib.request.Request(
            f"{API_URL}/api/hooks/event",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with urllib.request.urlopen(req, timeout=1.5) as resp:
            resp.read()  # Consume response without output — decisions handled by workflow_reminder.py

    except urllib.error.URLError as e:
        # OS service not running; output to stderr for debugging (doesn't block CC)
        event_name = sys.argv[1] if len(sys.argv) > 1 else "unknown"
        sys.stderr.write(f"[aiteam-hook] {event_name}: API unreachable - {e}\n")
    except Exception as e:
        # Log other errors to stderr as well
        event_name = sys.argv[1] if len(sys.argv) > 1 else "unknown"
        sys.stderr.write(f"[aiteam-hook] {event_name}: error - {e}\n")


def _main_chain_commands() -> list[str]:
    """The commands this session's main chain runs this script with, when this is the plugin's copy.

    With AI Team OS both a marketplace plugin and a source install, CC fires two
    byte-identical copies of every hook; only the plugin copy defers (CLAUDE_PLUGIN_ROOT
    is set for plugin hooks only, and __file__ lives under it). The main chain is what
    the settings.json of this session's config folder registers under hooks/ai-team-os/;
    the folder comes from hook_core's cc_config_dir, the only name taken from it. Any
    error means no commands, so the hook runs (fail-safe).
    """
    import importlib.util
    import json
    import os
    import sys
    from pathlib import Path
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if not plugin_root:
        return []
    try:
        if Path(plugin_root).resolve() not in Path(__file__).resolve().parents:
            return []
        _core = sys.modules.get("hook_core")
        if _core is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
            spec = importlib.util.spec_from_file_location("hook_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _core = sys.modules["hook_core"] = module
        settings = _core.cc_config_dir() / "settings.json"
        registered = json.loads(settings.read_text(encoding="utf-8")).get("hooks", {})
        commands = [str(hook.get("command", "")) for groups in registered.values() for group in groups
                    for hook in group.get("hooks", [])]
    except Exception:
        return []
    name = os.path.basename(__file__)
    return [command for command in commands if "ai-team-os" in command and name in command]


def _yield_if_superseded() -> None:
    """Exit 0 when the main chain covers this hook; a hook it does not register keeps running here."""
    if _main_chain_commands():
        raise SystemExit(0)


if __name__ == "__main__":
    _yield_if_superseded()
    main()
