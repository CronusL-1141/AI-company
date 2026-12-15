#!/usr/bin/env python3
"""Codex notice and unread output with an end-to-end HTTP deadline."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path
from uuid import UUID

HTTP_BUDGET_SECONDS = 1.5
MAX_RESPONSE_BYTES = 65_536
MAX_INPUT_CHARS = 65_536
MAX_CHANNELS = 3
MAX_LABEL_CHARS = 80
_CHANNEL_HEADINGS = ("【AI Team OS 信道】", "[AI Team OS channel] ")
_WAKE_MARKER_PREFIX = "[AI Team OS wake "


@lru_cache(maxsize=1)
def _user_notice():
    if "user_notice" in sys.modules:
        return sys.modules["user_notice"]
    spec = importlib.util.spec_from_file_location("user_notice", Path(__file__).with_name("user_notice.py"))
    if spec is None or spec.loader is None:
        raise ImportError("user_notice is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules["user_notice"] = module
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _start_module():
    """The start hook next to this file, which fetches and renders the direction memories."""
    spec = importlib.util.spec_from_file_location(
        "_aiteam_codex_session_bootstrap", Path(__file__).with_name("session_bootstrap_codex.py"),
    )
    if spec is None or spec.loader is None:
        raise ImportError("session_bootstrap_codex is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _hook_core():
    spec = importlib.util.spec_from_file_location(
        "_aiteam_unread_hook_core", Path(__file__).with_name("hook_core.py"),
    )
    if spec is None or spec.loader is None:
        raise ImportError("hook_core is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _NoAudit:
    """Stand-in when hook_core cannot load: the notices still go out, nothing is recorded."""

    def __init__(self) -> None:
        self.metadata: dict = {}

    def update(self, **values) -> None:
        self.metadata.update(values)

    def record(self, event: str, reason: str, output_chars: int = 0) -> None:
        pass


def _new_audit():
    """The shared invocation audit in Codex's own state directory, or the stand-in. Never raises.

    Loaded here rather than at import: a missing or older core must not stop
    the prompt's notices, only the audit.
    """
    try:
        return _hook_core().InvocationAudit(host="codex")
    except Exception:
        sys.stderr.write("[aiteam-hook] hook_core.py unavailable: invocation audit skipped\n")
        return _NoAudit()


class NotificationError(Exception):
    """Carry only a fixed, non-sensitive diagnostic code."""


def _identity(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise NotificationError("invalid_identity")
    if any(unicodedata.category(char)[0] == "C" or char.isspace() for char in value):
        raise NotificationError("invalid_identity")
    return value


def _quoted(value: object, limit: int = MAX_LABEL_CHARS) -> str:
    if not isinstance(value, str):
        raise NotificationError("invalid_response")
    clean = "".join(
        " " if unicodedata.category(char)[0] == "C" or char.isspace() else char
        for char in value
    )
    return json.dumps(" ".join(clean.split())[:limit], ensure_ascii=False)


def _request(url: str, deadline: float, payload: dict | None = None) -> dict:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NotificationError("http_deadline_exceeded")
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    from hook_core import open_api

    with open_api(request, remaining) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if time.monotonic() > deadline:
        raise NotificationError("http_deadline_exceeded")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise NotificationError("response_too_large")
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get("success") is False:
        raise NotificationError("invalid_response")
    return document


def _render(document: dict, reader: str, project_id: str, audit=None) -> str:
    data = document.get("data")
    if document.get("success") is not True or not isinstance(data, dict):
        raise NotificationError("invalid_response")
    if data.get("reader") != reader or data.get("project_id") != project_id:
        raise NotificationError("response_identity_mismatch")
    total, channels = data.get("total"), data.get("channels")
    if type(total) is not int or total < 0 or not isinstance(channels, list):
        raise NotificationError("invalid_response")
    if bool(total) != bool(channels):
        raise NotificationError("invalid_response")
    truncated = data.get("truncated", False)
    if type(truncated) is not bool:
        raise NotificationError("invalid_response")
    valid = []
    failed = 0
    latest = ""
    for entry in channels:
        try:
            if not isinstance(entry, dict):
                raise NotificationError("invalid_response")
            channel = _identity(entry.get("channel"))
            if type(entry.get("count")) is not int or entry["count"] <= 0:
                raise NotificationError("invalid_response")
            for key in ("latest_sender", "latest_excerpt", "latest_at"):
                if not isinstance(entry.get(key), str):
                    raise NotificationError("invalid_response")
            binding = json.dumps(
                {"channel": channel, "reader": reader, "project_id": project_id},
                ensure_ascii=False, separators=(",", ":"),
            )
            sender = _quoted(entry["latest_sender"])
            rendered = (
                f"参数={binding}，{entry['count']}条，发送者={sender}，"
                f"摘要={_quoted(entry['latest_excerpt'])}；先用上述channel调用channel_read，"
                "核对消息project_id；再用上述channel、reader、project_id调用channel_read_ack，"
                "last_read_at只填实际读到的最后一条消息created_at（不得使用摘要时间）。"
            )
            if not valid:
                # The unread endpoint lists channels from newest to oldest.
                latest = f"{sender} 在 {channel[:MAX_LABEL_CHARS]}"
            valid.append(rendered)
        except Exception:
            failed += 1
    if failed:
        if audit is not None:
            audit.update(render_failed=failed)
        sys.stderr.write(f"[AI Team OS] 渲染失败 {failed} 项 reason=render_partial_failure\n")
    if not total:
        if truncated:
            raise NotificationError("unread_scan_incomplete")
        return ""
    lines = [f"[AI Team OS] 信道未读 {total} 条。"]
    if len(valid) > 1 and not failed:
        lines[0] = f"[AI Team OS] {len(valid)} 个频道有人点名 {reader}（共 {total} 条，最新是 {latest}）。"
    lines.extend(valid[:MAX_CHANNELS])
    if len(valid) > MAX_CHANNELS:
        lines.append(f"另有{len(valid) - MAX_CHANNELS}个频道，请用channel_unread查询。")
    if failed:
        lines.append(f"渲染失败 {failed} 项，坏频道摘要已省略；请用channel_unread重新查询。")
    if truncated:
        lines.append("扫描未完成，当前计数仅为已扫描范围。")
    return " ".join(lines)


def _legacy_collect(reader: str, explicit: str, payload: dict, deadline: float, audit) -> str:
    # Keep the shared port-file selection in the unmodified sibling core.
    from hook_core import _get_api_url

    api_url = _get_api_url().rstrip("/")
    project_id = explicit
    if not project_id:
        audit.update(stage="resolve_project")
        cwd = payload.get("cwd") or os.getcwd()
        if not isinstance(cwd, str):
            raise NotificationError("invalid_payload")
        document = _request(
            f"{api_url}/api/context/resolve", deadline, {"cwd": cwd, "auto_create": False},
        )
        project_id = document.get("project_id")
        if not project_id and isinstance(document.get("project"), dict):
            project_id = document["project"].get("id")
        if not project_id:
            raise NotificationError("missing_project_binding")
    project_id = _identity(project_id)
    audit.update(resolved_project_id=project_id, stage="query_unread")
    query = urllib.parse.urlencode({"reader": reader, "project_id": project_id})
    document = _request(f"{api_url}/api/channels/unread?{query}", deadline)
    audit.update(stage="render")
    return _render(document, reader, project_id, audit)


def _is_canonical_uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _wake_receipt_id(payload: dict) -> str | None:
    """Extract the final envelope marker from a native Codex root prompt."""
    if payload.get("hook_event_name") != "UserPromptSubmit":
        return None
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.startswith(_CHANNEL_HEADINGS):
        return None
    _, newline, tail = prompt.rpartition("\n")
    if not newline or not tail.startswith(_WAKE_MARKER_PREFIX) or not tail.endswith("]"):
        return None
    wake_id = tail[len(_WAKE_MARKER_PREFIX):-1]
    if not all(_is_canonical_uuid(value) for value in (wake_id, payload.get("session_id"), payload.get("turn_id"))):
        return None
    return wake_id


def _collect(notice, start, reader: str, explicit: str, payload: dict, opening, owes_brief: bool,
             deadline: float, got: dict, audit) -> None:
    """Fetch into ``got`` as each answer arrives: the ledger, then the memories and the legacy badge.

    An owed start determines the notice event. The wake receipt belongs to the current prompt.
    """
    owed_start = opening.record.start if opening.owner else None
    source = payload.get("source") if isinstance(payload.get("source"), str) else ""
    event, source = ("SessionStart", owed_start["source"]) if owed_start is not None else ("UserPromptSubmit", source)

    options = {}
    wake_id = _wake_receipt_id(payload)
    if wake_id is not None:
        options["codex_wake_id"] = wake_id
    if os.environ.get("AITEAM_LAUNCH_ID"):
        try:
            from codex_observation import prompt_launch

            options["codex_launch"] = prompt_launch(payload, core=notice._core())
        except (ImportError, OSError, ValueError):
            pass  # Notice rendering still works if launch observation is unavailable.
    pending, reason = notice.fetch_ledger("codex", event, source, payload, reader=reader, project_id=explicit,
                                          timeout=1.0, deadline=deadline, **options)
    if reason == notice.CONTRACT_REFUSED:
        got.update(pending=pending, reason=reason)
        return
    if pending is not None and pending.project_id:
        resolved_project_id = _identity(pending.project_id)
        if explicit and explicit != resolved_project_id:
            got["error"] = "response_identity_mismatch"
            return
        audit.update(resolved_project_id=resolved_project_id)
    got.update(pending=pending, reason=reason)
    if wake_id and getattr(pending, "codex_skip_wake_id", "") == wake_id:
        got["stop"] = True
        return
    if owes_brief:
        got["memories"] = start.direction_memories(notice, payload, pending, reason, explicit=explicit,
                                                   timeout=max(0.05, deadline - time.monotonic()))
    if reason in ("unsupported", "error"):
        # A reachable older/broken ledger must not silence the existing channel
        # context, identity checks, scan completeness or read/ack instructions.
        try:
            got["legacy"] = (_legacy_collect(reader, explicit, payload, deadline, audit), "no_unread")
        except Exception as error:
            got["legacy"] = ("", _failure(error))


def _failure(error: BaseException) -> str:
    """The audit reason of an exception in the fetch."""
    if isinstance(error, NotificationError):
        return str(error)
    return "http_deadline_exceeded" if isinstance(error, TimeoutError) else "unread_request_failed"


def _local_line(notice, payload: dict, catalog_id: str, events=None):
    """A local entry once per session: (user line, model note), or None when already shown."""
    return notice.claim_local(
        catalog_id, {}, host="codex", session_id=str(payload.get("session_id") or ""),
        cwd=str(payload.get("cwd") or os.getcwd()), event="UserPromptSubmit", key=catalog_id, events=events,
    )


def _migrating_notice(notice, payload: dict, lock):
    """data_dir_migrating once per session while a migration holds the data directory."""
    return notice.claim_local(
        "data_dir_migrating", notice._core().migration_notice_params(lock), host="codex",
        session_id=str(payload.get("session_id") or ""), cwd=str(payload.get("cwd") or os.getcwd()),
        event="UserPromptSubmit", key="data_dir_migrating",
    )


def _deliver(notice, reader: str, explicit: str, payload: dict, audit) -> tuple[int, str]:
    """This prompt's output and its audit reason: its own notices, or what a start still owes.

    A prompt that finds something owed and nobody delivering it delivers it (the
    session record, user_notice.begin_prompt): an owed start's notices, and the
    memory section while it is owed. Everything ends by HTTP_BUDGET_SECONDS. One
    user line per output: the ledger's, else E34, else E35, else E01.

    A sub-agent thread's prompt says nothing: it carries its root session's id, so
    the ledger would hand it the root's notices (mentions with their clear calls
    among them) and count them as given to the root.
    """
    if payload.get("agent_id") or payload.get("agent_type"):
        return 0, "child_thread"
    deadline = time.monotonic() + HTTP_BUDGET_SECONDS
    session_id = str(payload.get("session_id") or "")
    core = notice._core()
    lock = core.migration_lock() if core is not None else None
    if lock is not None:  # the service is stopped on purpose for a data directory migration: no API call
        local = _migrating_notice(notice, payload, lock)
        emitted = notice.emit("codex", "UserPromptSubmit", user_text=local[0], model_text=local[1]) if local else 0
        return int(emitted), "data_dir_migrating"
    audit.update(stage="fetch_pending", resolved_project_id=explicit or None)
    opening = notice.begin_prompt("codex", session_id)
    owes_brief = opening.owner and notice.owes_brief("codex", opening.record, opening.t0, prompt=True)
    owed_start = opening.record.start if opening.owner else None
    # The start hook renders what a start owes; a prompt owing nothing never loads it.
    start = _start_module() if owes_brief or owed_start is not None else None
    got: dict = {}
    # Socket timeouts alone reset on each read; bound even slow-drip/DNS waits.

    def work() -> None:  # an exception becomes the audit reason, never a traceback
        try:
            _collect(notice, start, reader, explicit, payload, opening, owes_brief, deadline, got, audit)
        except Exception as error:
            got["error"] = _failure(error)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    late = worker.is_alive()
    got = dict(got)
    if got.get("error"):
        return 0, got["error"]
    if got.get("stop") and not late:
        # Leave any outstanding start notices and memories for a real prompt.
        if opening.owner:
            fetched = notice.Fetched()
            plan = notice.decide("codex", notice.PROMPT, opening, fetched)
            notice.finish("codex", session_id, notice.settle(
                "codex", notice.PROMPT, opening, fetched, plan, delivered=False,
            ))
        emitted = notice.emit("codex", "UserPromptSubmit", extra={"continue": False})
        return int(emitted), "acknowledged_wake"
    pending, reason = got.get("pending"), got.get("reason", "timeout")
    if reason == notice.CONTRACT_REFUSED:
        audit.update(stage="write_stdout")
        emitted = notice.emit_contract_refusal("codex", "UserPromptSubmit", payload, opening, pending)
        return int(emitted), reason
    lines, located, memories = got.get("memories", (None, notice.ERROR if owes_brief else notice.NOT_TRIED,
                                                     notice.NOT_TRIED))
    badge, badge_reason = got.get("legacy", ("", ""))
    fetched = notice.Fetched.of(reason, start_source=owed_start["source"] if owed_start else "", pending=pending,
                                located=located, memories=memories, memory_lines=lines)
    plan = notice.decide("codex", notice.PROMPT, opening, fetched,
                         gen_same=not owes_brief or notice.same_context("codex", session_id, opening))
    due = [(entry, None) for entry in plan.lines]
    quiet = False
    if reason == "unreachable":
        # This turn's start runs alongside and may have recorded itself meanwhile.
        quiet = notice.still_starting(notice.current_start("codex", session_id))
        if not quiet:  # a startup E01 already shown suppresses it; an uncertain resumed start does not
            due.append(("api_down", {"SessionStart:startup", "UserPromptSubmit"}))
            notice.mark_api_down("codex")
    # One line per output: claim in order and stop at the first not said yet; the rest wait unclaimed.
    shown = next(filter(None, (_local_line(notice, payload, entry, events) for entry, events in due)), None)
    local = [shown] if shown else []
    context = "\n".join(part for part in (
        start.READY if owed_start is not None and pending is not None else "",
        start.memory_text(notice, plan.send, lines) if start is not None else "",
        notice.OWED_NOTHING_NEW if plan.nothing_new else "",
        pending.model_text if pending is not None else "",
        *(note for _line, note in local), badge,
    ) if part)
    user_text = pending.user_text if pending is not None and pending.user_text else (local[0][0] if local else "")
    if user_text or context:
        audit.update(stage="write_stdout")
    emitted = notice.emit("codex", "UserPromptSubmit", user_text=user_text, model_text=context,
                          delivery_ids=pending.delivery_ids if pending is not None else None)
    notice.finish("codex", session_id, notice.settle("codex", notice.PROMPT, opening, fetched, plan,
                                                     delivered=emitted.delivered))
    if reason == "unreachable":
        return int(emitted), "api_starting" if quiet else "api_unreachable"
    if emitted:
        return int(emitted), "notification_emitted"
    if late:
        return 0, "http_deadline_exceeded"
    if badge_reason:
        return 0, badge_reason
    return 0, "http_deadline_exceeded" if reason in ("timeout", "reset") else "no_notice"


def main() -> None:
    """Only an explicitly confirmed, consumed native reminder may stop the prompt."""
    audit = _new_audit()
    audit.record("started", "started")
    reason = "unread_request_failed"
    output_chars = 0
    try:
        audit.update(stage="validate_arguments")
        if len(sys.argv) not in (2, 3):
            raise NotificationError("missing_reader")
        reader = _identity(sys.argv[1])
        audit.update(reader=reader)
        explicit = _identity(sys.argv[2]) if len(sys.argv) == 3 else ""
        audit.update(stage="read_stdin")
        # The host writes UTF-8, whatever the locale's code page.
        raw = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8").read(MAX_INPUT_CHARS + 1)
        if len(raw) > MAX_INPUT_CHARS:
            raise NotificationError("invalid_payload")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise NotificationError("invalid_payload")
        cwd = payload.get("cwd") or os.getcwd()
        audit.update(cwd_provided="cwd" in payload,
                     cwd_hash=hashlib.sha256(cwd.encode()).hexdigest() if isinstance(cwd, str) else None)
        output_chars, reason = _deliver(_user_notice(), reader, explicit, payload, audit)
        if audit.metadata.get("render_failed"):
            reason = "render_partial_failure"
        if reason in ("no_notice", "no_unread", "notification_emitted", "render_partial_failure", "child_thread",
                      "acknowledged_wake"):
            audit.update(stage="complete")
        else:
            sys.stderr.write(
                f"[AI Team OS] 渲染失败 1 项 reason={reason}\n"
                if audit.metadata.get("stage") == "render" else reason + "\n"
            )
    except NotificationError as error:
        reason = str(error)
        sys.stderr.write(
            f"[AI Team OS] 渲染失败 1 项 reason={reason}\n"
            if audit.metadata.get("stage") == "render" else reason + "\n"
        )
    except Exception:
        reason = "unread_request_failed"
        sys.stderr.write(
            f"[AI Team OS] 渲染失败 1 项 reason={reason}\n"
            if audit.metadata.get("stage") == "render" else reason + "\n"
        )
    finally:
        audit.record("outcome", reason, output_chars)


if __name__ == "__main__":
    # A fetch past its deadline may still be running: the shared core ends the process with no teardown
    # (hook_core.run_and_exit). Without the core the interpreter ends it and that fetch is not joined: the
    # notices read through plain urlopen, which a dripping reply keeps alive, so it may still race the teardown.
    try:
        _end = _hook_core().run_and_exit
    except Exception:
        main()
    else:
        _end(main)
