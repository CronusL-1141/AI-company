#!/usr/bin/env python3
"""The guard's entry for sessions that still run it as a process.

Claude Code posts its tool calls to the service now, which judges them there
(aiteam.api.cc_tool_guard). A session opened before the update, or one whose settings a
v1.19.0 desktop app wrote, still starts this file before a tool runs. It hands the
payload to the same judgement and prints the answer. Kept for one release.

Nothing is judged here: a service that does not answer means no check, as it does for
every hook. A PostToolUse invocation says nothing, there is nothing left to guard.

Usage: workflow_reminder.py <PreToolUse|PostToolUse>, the payload on stdin.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import urllib.request

PATH = "/api/hooks/cc/guard"
HOST_S = 5.0  # what Claude Code gives this process before it runs the tool anyway
ANSWER_S = 3.5  # and what the service may take of it, less the time this process took to start
WAY_BACK_S = 0.75  # its answer is waited for this much longer: it may still refuse what it could not judge


def process_age() -> float:
    """Seconds since this process started, from the system's record; 0.0 where it cannot be read.

    Claude Code counts from there, and on a saturated machine the interpreter alone took
    up to 3.6 s to reach this file.
    """
    try:
        if sys.platform == "darwin":
            import ctypes
            import struct

            mib = (ctypes.c_int * 4)(1, 14, 1, os.getpid())  # CTL_KERN, KERN_PROC, KERN_PROC_PID
            info = ctypes.create_string_buffer(1024)  # struct kinfo_proc, 648 bytes on 64-bit macOS
            size = ctypes.c_size_t(len(info))
            if ctypes.CDLL(None).sysctl(mib, 4, info, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
                return 0.0
            seconds, micros = struct.unpack_from("qi", info, 0)  # kp_proc.p_starttime, a struct timeval
            age = time.time() - (seconds + micros / 1e6)
        elif sys.platform.startswith("linux"):
            with open("/proc/self/stat", encoding="ascii") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])  # field 22, starttime, after the command name
            with open("/proc/uptime", encoding="ascii") as f:
                age = float(f.read().split()[0]) - ticks / os.sysconf("SC_CLK_TCK")
        else:
            return 0.0
    except Exception:
        return 0.0
    return age if 0.0 <= age < 60.0 else 0.0  # a hook lives seconds: anything else is a clock that moved


def _core():
    """hook_core beside this file: the service's address and the opener for it."""
    held = sys.modules.get("hook_core")
    if held is not None:
        return held
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
    spec = importlib.util.spec_from_file_location("hook_core", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["hook_core"] = module
    spec.loader.exec_module(module)
    return module


def ask(payload: bytes, age: float) -> dict:
    """The service's hook output for `payload`; raises when it does not give one."""
    core = _core()
    left = max(0.1, ANSWER_S - age)
    request = urllib.request.Request(f"{core._get_api_url()}{PATH}?answer_within={left:.2f}", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
    with core.open_api(request, timeout=left + WAY_BACK_S) as response:
        return json.loads(response.read().decode("utf-8"))


def main(payload: bytes, age: float = 0.0) -> int:
    """Print the service's answer to the tool call `payload` and return the exit code: 2 refuses it."""
    try:
        if json.loads(payload).get("hook_event_name") != "PreToolUse":
            return 0
        output = ask(payload, age)
    except Exception:
        return 0  # no service, no check; the session's start says that the service is away
    specific = output.get("hookSpecificOutput") or {}
    if output:
        sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False).encode("utf-8"))
        sys.stdout.flush()
    if specific.get("permissionDecision") != "deny":
        return 0
    # Claude Code falls back to stderr when it cannot use the document.
    sys.stderr.buffer.write(specific.get("additionalContext", "").encode("utf-8"))
    sys.stderr.flush()
    return 2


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
    sys.exit(main(sys.stdin.buffer.read(), process_age()))
