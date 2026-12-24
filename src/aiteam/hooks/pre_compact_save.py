#!/usr/bin/env python3
"""PreCompact and PostCompact hook: move the session record across a compaction.

A compaction takes the brief out of the context, so the record must stop saying
it is there (docs/session-brief-slim-design.md §10.3.4, §10.3.6). PreCompact
only notes the generation being compacted (``compacting``): the compaction may
still be cancelled. The compact start opens the next generation itself;
PostCompact covers a compact start that never ran, opening one only while the
record is still at the noted generation, so it never undoes what a compact
start that finished first recorded. Both move the record as user_notice's
decide and settle say (``compaction``). A sub-agent's compaction, named by an
``agent_id``, comes with its session's id too: the session's context stays, and
so does its record. Registered for both events as ``pre_compact_save.py`` and
``pre_compact_save.py PostCompact``; the branch follows the event the host names
in its input, the argument when it names none.

Claude Code posts both events to the service, which does the same with ``compaction`` and
``trace`` (aiteam.api.cc_turns); this script serves sessions opened before it did.

Neither event sends a request or prints anything (PostCompact output is shown to
the user as is). PreCompact also appends one line to ``compact-events.jsonl`` in
the OS data directory, an offline trace with the input's size (``raw_bytes``):
159 lines once had trigger=unknown and no session id, an empty stdin nobody
explained. Without a data directory nothing is written (run time creates none).

Usage: python -m aiteam.hooks.pre_compact_save [PostCompact]
"""

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def _load(name: str):
    """Load a shared module next to this file (hook_core, user_notice); None if it cannot load."""
    module = sys.modules.get(name)
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop(name, None)
        return None


def _read_payload() -> tuple[dict, int]:
    """The hook input as an object ({} when unreadable) and its size in characters."""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
    except Exception:
        return {}, 0
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    return (payload if isinstance(payload, dict) else {}), len(raw)


def _event(payload: dict) -> str:
    """The event the host names in its input; the argument when it names none."""
    named = payload.get("hook_event_name")
    if named in ("PreCompact", "PostCompact"):
        return named
    return "PostCompact" if sys.argv[1:2] == ["PostCompact"] else "PreCompact"


def trace(data_dir: Path, payload: dict, raw_bytes: int) -> None:
    """Append the offline line of a PreCompact; ``agent_id`` is there when it was a sub-agent's. Raises OSError."""
    record = {
        "trigger": payload.get("trigger", "unknown") if payload else "unknown",
        "timestamp": datetime.now(UTC).isoformat(),
        "raw_bytes": raw_bytes,
    }
    if payload:
        record.update(transcript_path=payload.get("transcript_path", ""), session_id=payload.get("session_id", ""))
        if agent_id := payload.get("agent_id"):
            record["agent_id"] = agent_id
    with open(data_dir / "compact-events.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")


def main() -> None:
    payload, raw_bytes = _read_payload()
    try:
        event = _event(payload)
        session_id = payload.get("session_id")
        notice = _load("user_notice")
        if notice is not None and isinstance(session_id, str) and session_id and not payload.get("agent_id"):
            notice.compaction("cc", session_id, event)
        core = _load("hook_core") if event == "PreCompact" else None
        if core is not None:
            trace(core.os_data_dir(), payload, raw_bytes)
    except Exception:
        pass  # never block or disturb a compaction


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
