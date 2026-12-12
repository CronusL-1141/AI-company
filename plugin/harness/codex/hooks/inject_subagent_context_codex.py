#!/usr/bin/env python3
"""Offer a query-tool index and optional verified Codex task binding.

Captured native SubagentStart payloads do not carry task_id or project_id. They
therefore produce no task-binding output. The optional top-level pair below is an explicit
input contract, not a claim that the current host supplies it. Dispatch text
already visible to an agent remains usable without this hook; we never recover
it from transcripts, inherited environment identities, or OS discovery APIs.
"""

from __future__ import annotations

import atexit
import importlib.util
import io
import json
import queue
import re
import sys
import threading
import urllib.request
from pathlib import Path

MAX_INPUT_CHARS = 65_536
MAX_RESPONSE_BYTES = 65_536
HTTP_BUDGET_SECONDS = 1.5
UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not turn one precise task lookup into additional requests."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _binding(payload: dict) -> tuple[str, str] | None:
    """The payload's (task_id, project_id), lowercased; None unless both are UUIDs."""
    values = (payload.get("task_id"), payload.get("project_id"))
    if any(not isinstance(value, str) or not UUID_PATTERN.fullmatch(value) for value in values):
        return None
    return values[0].lower(), values[1].lower()


def _verified(task_id: str, project_id: str) -> bool:
    # Defer even API URL discovery until the current event provides both IDs.
    # The shared stdlib selector preserves the existing dynamic API port setup.
    from hook_core import _get_api_url, api_opener

    # Only id and project_id are checked: leave the memo view out, or a long memo
    # history alone passes MAX_RESPONSE_BYTES. An older API ignores the parameter.
    url = f"{_get_api_url().rstrip('/')}/api/tasks/{task_id}?include_memos=false"
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    opener = api_opener(NoRedirect)
    with opener.open(request, timeout=HTTP_BUDGET_SECONDS) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        return False
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get("success") is not True:
        return False
    task = document.get("data")
    return (
        isinstance(task, dict)
        and task.get("id") == task_id
        and task.get("project_id") == project_id
    )


def _verified_in_budget(task_id: str, project_id: str) -> bool:
    """``_verified`` bounded as a whole, slow response bodies included; False on any failure."""
    result: queue.Queue[bool] = queue.Queue(maxsize=1)

    def verify() -> None:
        try:
            result.put(_verified(task_id, project_id))
        except Exception:
            result.put(False)

    # A daemon only bounds this invocation. It must be gone before an interpreter teardown (hook_core's process
    # exit section says why): the script ends through run_and_exit, which has none; without the core beside this
    # file the lookup fails at its first line, and the join at exit lets that thread finish first.
    worker = threading.Thread(target=verify, daemon=True)
    worker.start()
    atexit.register(worker.join, HTTP_BUDGET_SECONDS)
    try:
        return result.get(timeout=HTTP_BUDGET_SECONDS)
    except queue.Empty:
        return False


def _tool_index(payload: dict) -> str:
    """The query-tool index session_bootstrap_codex renders for a subagent; "" if it cannot."""
    try:
        spec = importlib.util.spec_from_file_location(
            "_aiteam_codex_bootstrap", Path(__file__).with_name("session_bootstrap_codex.py")
        )
        if spec is None or spec.loader is None:
            return ""
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        return bootstrap._tool_index({**payload, "agent_id": payload.get("agent_id") or "subagent"})
    except Exception:
        return ""


def _binding_context(task_id: str, project_id: str) -> str:
    return (
        f"[AI Team OS] 当前派单绑定已核对：task_id={task_id}，project_id={project_id}。"
        f"原派单已授权的记录操作可使用 task_memo_read(task_id=\"{task_id}\")、"
        f"task_memo_add(task_id=\"{task_id}\")。"
        "记录是否执行、范围与频率均以原派单为准；本绑定不增加操作权限。"
    )


def main() -> None:
    """The tool index, then the binding once the API confirms it; a failure is one stderr line, never a traceback."""
    try:
        # The host writes UTF-8, whatever the locale's code page.
        raw = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8").read(MAX_INPUT_CHARS + 1)
        if len(raw) > MAX_INPUT_CHARS:
            return
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "SubagentStart":
            return
        contexts = [index] if (index := _tool_index(payload)) else []
        binding = _binding(payload)
        if binding is not None and _verified_in_budget(*binding):
            contexts.append(_binding_context(*binding))
        _emit(contexts)
    except Exception as error:  # the host gets no document; one line says why
        sys.stderr.write(f"[aiteam-codex-subagent] no context: {type(error).__name__}\n")


def _emit(contexts: list[str]) -> None:
    """One document through user_notice.emit: UTF-8, as the host reads it, whatever the locale's code page."""
    if contexts:
        import user_notice  # beside this file, as hook_core is

        user_notice.emit("codex", "SubagentStart", model_text="\n\n".join(contexts))


if __name__ == "__main__":
    try:
        from hook_core import run_and_exit
    except ImportError:  # no shared core beside this file: the interpreter ends it (the lookup is joined first)
        main()
    else:  # a lookup past its budget is still running: no teardown (hook_core.run_and_exit)
        run_and_exit(main)
