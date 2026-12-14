"""Bounded, event-driven redelivery of identified Codex completion observations.

The outbox is shared by every installation of the user (one state folder), so a hook of
another interface contract generation may have queued a record, and after an update that
hook no longer runs. Each record carries the contract of the hook that queued it (NULL: a
hook from before contracts) and is replayed declaring that contract (NULL: no contract
header, served as undeclared), whichever hook replays it. A completion the service recorded
leaves, whoever queued it. A refusal (426) settles a record of this hook's generation only;
another generation's refused record stays queued, as the service may take that generation
again later, and is never sent as another one. Each generation counts its own records
against MAX_PENDING.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sqlite3
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5

if TYPE_CHECKING:
    from send_event_codex import HookDeadline

MAX_PENDING = 256
MAX_ATTEMPTS = 4
PRIMARY_TIMEOUT = 1.5
REPLAY_BUDGET = 0.35
_OUTBOX_LOCK_TIMEOUT = 0.025
_OUTBOX_TRANSACTION_BUDGET = 0.1
_UNREAD_HEADER = "X-Aiteam-Codex-Unread"
# The installed hook is standard-library only. Keep in sync with aiteam.types.CHANNEL_NAME_PATTERN.
_CHANNEL_NAME = re.compile(r"team:[a-zA-Z0-9_\-]+|project:[a-zA-Z0-9_\-]+|global")
# Keep ACK arguments aligned with the API wake template's NAME_PATTERN.
_ACK_ARGUMENT = re.compile(r"[A-Za-z0-9_\-]{1,64}")
_MAX_UNREAD_COUNT = 2_147_483_647
_RECEIPT_LIMIT = 16385
# The reason of a completion the service refused for this hook's interface contract.
CONTRACT_REFUSED = "contract_refused"
_OUTBOX_COLUMNS = (
    "id TEXT PRIMARY KEY, api_url TEXT NOT NULL, payload TEXT NOT NULL, "
    "attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, contract INTEGER"
)


class DeliveryResult(NamedTuple):
    state: str
    reason: str
    unread_context: str = ""


def _identifier(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value) else ""


def _call_id(payload: dict) -> str:
    return _identifier(payload.get("tool_call_id")) or _identifier(payload.get("tool_use_id"))


def _metadata(payload: dict) -> dict | None:
    if payload.get("harness") != "codex" or payload.get("hook_event_name") != "PostToolUse":
        return None
    call_id = _call_id(payload)
    session_id = _identifier(payload.get("session_id"))
    tool_name = _identifier(payload.get("tool_name"))
    if not call_id or not session_id or not tool_name:
        return None
    metadata = {
        "harness": "codex", "hook_event_name": "PostToolUse",
        "session_id": session_id, "tool_name": tool_name, "tool_call_id": call_id,
        "_codex_completion_replay": True,
    }
    for field in ("agent_id", "agent_type", "turn_id"):
        value = _identifier(payload.get(field))
        if value:
            metadata[field] = value
    observed = payload.get("_codex_completion_observed_at")
    if isinstance(observed, str) and len(observed) <= 64:
        try:
            instant = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            if instant.tzinfo is not None and instant <= datetime.now(UTC):
                metadata["_codex_completion_observed_at"] = instant.astimezone(UTC).isoformat()
        except ValueError:
            pass
    return metadata


def _is_canonical_uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _is_live_cli_root(payload: dict) -> bool:
    # Only the sender's enriched observation is passed here. The API verifies the
    # session's standalone Orca binding before returning any hint.
    session_id = payload.get("session_id")
    observation = payload.get("codex_observation")
    return (
        not payload.get("_codex_completion_replay")
        and _is_canonical_uuid(session_id)
        and _is_canonical_uuid(payload.get("turn_id"))
        and isinstance(observation, dict)
        and observation.get("source_kind") == "cli"
        and observation.get("parent_thread_id") is None
        and observation.get("actor_id") == observation.get("root_session_id") == session_id
    )


def _unread_context(result: dict, payload: dict) -> str:
    hint = result.get("codex_unread_hint")
    if not _is_canonical_uuid(result.get("activity_id")) or not isinstance(hint, dict):
        return ""
    if hint.get("session_id") != payload["session_id"] or hint.get("turn_id") != payload["turn_id"]:
        return ""
    channel, wake_id, count = hint.get("channel"), hint.get("wake_id"), hint.get("count")
    if (
        not isinstance(channel, str) or len(channel) > 100 or not _CHANNEL_NAME.fullmatch(channel)
        or not _is_canonical_uuid(wake_id)
        or type(count) is not int or not 1 <= count <= _MAX_UNREAD_COUNT
    ):
        return ""
    read = (
        f'AI Team OS 有 {count} 条新的未读点名。可用 channel_read(channel="{channel}", '
        f'wake_id="{wake_id}", limit=200) 读取。'
    )
    if "reader" not in hint and "project_id" not in hint:
        return read  # Older API versions only supplied the read pointer.
    reader, project_id = hint.get("reader"), hint.get("project_id")
    if not all(isinstance(arg, str) and _ACK_ARGUMENT.fullmatch(arg) for arg in (reader, project_id)):
        return ""
    return read + (
        "若已读条数少于 total，保留起始频道和 wake_id，用累计已读条数作为 wake_offset 续读。读完所有页再确认。\n"
        f'每个实际返回的频道只调用一次 channel_read_ack(channel=<channel>, reader="{reader}", '
        f'project_id="{project_id}", last_read_at=<created_at>)。'
        "last_read_at 填本频道实际读到的最后一条消息的 created_at。"
        "先补读本项目、本频道收件箱里更早或同一时刻的未读。"
    )


@contextlib.contextmanager
def _outbox(path: Path, deadline: HookDeadline) -> Iterator[sqlite3.Connection]:
    with deadline.write_transaction(path, lock_timeout=_OUTBOX_LOCK_TIMEOUT) as connection:
        connection.execute(f"CREATE TABLE IF NOT EXISTS completions ({_OUTBOX_COLUMNS})")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(completions)")}
        if "contract" not in columns:  # created by a hook from before contracts
            connection.execute("ALTER TABLE completions ADD COLUMN contract INTEGER")
        yield connection


def _diagnostic(reason: str) -> None:
    sys.stderr.write(f"[aiteam-codex-completion] {reason}\n")


def _post_receipt(
    payload: dict, api_url: str, deadline: HookDeadline, *, contract: int | None,
    request_unread: bool = False,
) -> DeliveryResult:
    """A HTTP success alone is not acknowledgement of persistent correlation. The request
    declares *contract*, the generation of the hook that queued the completion; None sends
    it without a contract, as a hook from before contracts did."""
    import http.client
    import urllib.error
    import urllib.request

    import hook_core

    try:
        with deadline.enforce():
            data = json.dumps(payload).encode()
            if len(data) > hook_core.MAX_PAYLOAD_BYTES:
                payload = _metadata(payload)
                data = json.dumps(payload).encode()
                request_unread = False
            headers = {"Content-Type": "application/json"}
            if contract is not None:
                headers[hook_core.CONTRACT_HEADER] = str(contract)
            if request_unread:
                headers[_UNREAD_HEADER] = "1"
            request = urllib.request.Request(
                f"{api_url}/api/hooks/event", data=data, headers=headers, method="POST",
            )
            with hook_core.open_api(request, deadline.remaining(), declare=contract is not None) as response:
                result = json.loads(response.read(_RECEIPT_LIMIT))
        call_id = _call_id(payload)
        if (isinstance(result, dict) and result.get("completion_recorded") is True
                and result.get("tool_call_id") == call_id and result.get("activity_id")):
            context = _unread_context(result, payload) if request_unread else ""
            return DeliveryResult("posted", "posted", context)
        _diagnostic("completion_unconfirmed")
        return DeliveryResult("error", "post_other")
    except TimeoutError:
        _diagnostic("completion_timeout")
        return DeliveryResult("post_unreachable", "post_timeout")
    except urllib.error.HTTPError as error:
        if _refused_for_contract(error, deadline):
            _diagnostic("completion_contract_refused")
            return DeliveryResult("error", CONTRACT_REFUSED)
        _diagnostic("completion_unreachable")
        return DeliveryResult("post_unreachable", "post_other")
    except urllib.error.URLError:
        _diagnostic("completion_unreachable")
        return DeliveryResult("post_unreachable", "post_other")
    except (http.client.HTTPException, OSError, ValueError):
        _diagnostic("completion_unconfirmed")
        return DeliveryResult("error", "post_other")


def _refused_for_contract(error, deadline: HookDeadline) -> bool:
    """Whether an error answer is the service's refusal of this hook's interface contract
    (hook_core.contract_refusal); an answer that cannot be read in time is not."""
    import http.client

    import hook_core

    try:
        with deadline.enforce():
            body = error.read(_RECEIPT_LIMIT)
    except (OSError, http.client.HTTPException):  # the deadline's TimeoutError included
        return False
    return hook_core.contract_refusal(error.code, body) is not None


def _queue_current(path: Path, api_url: str, current_id: str, metadata: dict, deadline: HookDeadline) -> bool:
    import hook_core

    try:
        with _outbox(path, deadline) as connection:
            existing = connection.execute(
                "SELECT id FROM completions WHERE id=?", (current_id,),
            ).fetchone()
            count, = connection.execute(
                "SELECT COUNT(*) FROM completions WHERE contract=?", (hook_core.API_CONTRACT,),
            ).fetchone()
            if not existing and count >= MAX_PENDING:
                _diagnostic("outbox_full")
                return False
            connection.execute(
                "INSERT OR IGNORE INTO completions(id,api_url,payload,created_at,contract) VALUES (?,?,?,?,?)",
                (current_id, api_url, json.dumps(metadata), time.time(), hook_core.API_CONTRACT),
            )
            connection.execute(
                "UPDATE completions SET attempts=attempts+1 WHERE id=? AND contract=?",
                (current_id, hook_core.API_CONTRACT),
            )
        return True
    except (OSError, sqlite3.Error):
        _diagnostic("outbox_unavailable")
        return False


def _settle(path: Path, item_id: str, result: DeliveryResult, deadline: HookDeadline) -> bool:
    """Take a completion the service answered out of the outbox; True once that is written.

    A recorded completion leaves, whoever queued it. A refusal is of this hook's contract
    (CONTRACT_REFUSED; the service refuses every redelivery until one side is updated),
    so it settles a record of this generation only.
    """
    import hook_core

    if result.state == "posted":
        statement, values = "DELETE FROM completions WHERE id=?", (item_id,)
    elif result.reason == CONTRACT_REFUSED:
        statement, values = "DELETE FROM completions WHERE id=? AND contract=?", (item_id, hook_core.API_CONTRACT)
    else:
        return False
    try:
        with _outbox(path, deadline) as connection:
            connection.execute(statement, values)
        return True
    except (OSError, sqlite3.Error):
        _diagnostic("ack_not_persisted")
        return False


def _replay_pending(path: Path, api_url: str, current_id: str | None, deadline: HookDeadline) -> None:
    import hook_core

    deadline = deadline.cap(REPLAY_BUDGET)
    try:
        with deadline.enforce():
            if not path.exists():
                return
        with _outbox(path, deadline) as connection:
            row = connection.execute(
                "SELECT id,payload,contract FROM completions WHERE api_url=? AND attempts<? "
                "AND id!=? ORDER BY created_at,id LIMIT 1",
                (api_url, MAX_ATTEMPTS, current_id or ""),
            ).fetchone()
            if row:
                connection.execute("UPDATE completions SET attempts=attempts+1 WHERE id=?", (row[0],))
        if row:
            item_id, encoded, contract = row
            payload = json.loads(encoded)
            if not isinstance(payload, dict):
                raise ValueError("Expected a queued completion object")
            result = _post_receipt(payload, api_url, deadline, contract=contract)
            if result.reason == CONTRACT_REFUSED and contract != hook_core.API_CONTRACT:
                _diagnostic("replay_contract_refused_kept")
            elif _settle(path, item_id, result, deadline):
                _diagnostic("completion_replayed" if result.state == "posted" else "replay_contract_refused")
    except (OSError, sqlite3.Error, ValueError):
        _diagnostic("replay_unconfirmed")


def _post_observation(
    payload: dict, api_url: str, deadline: HookDeadline, extra_essential_fields: frozenset[str],
) -> tuple[str, str]:
    import hook_core

    stderr = io.StringIO()
    try:
        with deadline.enforce(), contextlib.redirect_stderr(stderr):
            state = str(hook_core.post_event(
                payload, api_url, extra_essential_fields=extra_essential_fields,
            ))
    except TimeoutError:
        return "error", "post_timeout"
    if state == "posted":
        return state, "posted"

    # Keep known error suffixes only. Core logs may contain local paths or payload.
    detail = stderr.getvalue().rstrip()
    if detail.endswith((": error - timed out", ": API unreachable - <urlopen error timed out>")):
        return state, "post_timeout"
    event = payload["hook_event_name"]
    http_error = re.search(
        re.escape(f"[aiteam-hook] {event}: API unreachable - HTTP Error ")
        + r"([45][0-9]{2}): [^\r\n]*$", detail,
    )
    if state == "post_unreachable" and http_error:
        return state, f"http_{http_error.group(1)}"
    return state, "post_other"


def post_event(
    payload: dict, api_url: str, state_dir: Path, *, deadline: HookDeadline,
    extra_essential_fields: frozenset[str] = frozenset(),
) -> DeliveryResult:
    """Deliver normally, then spend at most one small attempt on this outbox.

    Queue records never contain tool input/output, credentials, or transcripts.
    Exhausted records remain unconfirmed. No timer or process resumes them. A
    completion the service refuses for this hook's interface contract is recorded as
    CONTRACT_REFUSED and leaves the outbox (_settle).
    """
    import hook_core

    path = state_dir / "completion-outbox.sqlite3"
    metadata = _metadata(payload)
    current_id = None
    if metadata is not None:
        # Capture once, before network work; queued replays keep this original value.
        payload = {**payload, "_codex_completion_observed_at": datetime.now(UTC).isoformat()}
        metadata["_codex_completion_observed_at"] = payload["_codex_completion_observed_at"]
        current_id = str(uuid5(NAMESPACE_URL, json.dumps([
            api_url, metadata["session_id"], metadata.get("agent_id", ""),
            metadata["tool_call_id"], metadata["tool_name"],
        ], separators=(",", ":"))))
        queue_deadline = deadline.cap(_OUTBOX_TRANSACTION_BUDGET)
        queued = _queue_current(path, api_url, current_id, metadata, queue_deadline)
        primary_deadline = deadline.cap(PRIMARY_TIMEOUT)
        result = _post_receipt(payload, api_url, primary_deadline, contract=hook_core.API_CONTRACT,
                               request_unread=_is_live_cli_root(payload))
        if queued:
            _settle(path, current_id, result, deadline.cap(_OUTBOX_TRANSACTION_BUDGET))
    else:
        primary_deadline = deadline.cap(PRIMARY_TIMEOUT)
        result = DeliveryResult(*_post_observation(payload, api_url, primary_deadline, extra_essential_fields))

    _replay_pending(path, api_url, current_id, deadline)
    return result
