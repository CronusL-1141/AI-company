"""What to do about a tool call the host refused: which kind of refusal it is, and whether to try again."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Literal

from aiteam.paths import DEFAULT_DATA_DIR, os_data_dir

logger = logging.getLogger(__name__)

DenialCategory = Literal[
    "recoverable_with_retry",
    "recoverable_with_workaround",
    "needs_user_approval",
    "permanent_denial",
]

# Dangerous Bash patterns that need user approval
_DANGEROUS_BASH_PATTERNS = [
    r"rm\s+-[a-z]*r[a-z]*\s+[/~]",  # rm -rf / or rm -rf ~
    r"git\s+push\s+.*--force",        # git push --force
    r"git\s+push\s+.*-f\b",           # git push -f
    r"git\s+reset\s+--hard",          # git reset --hard
    r"git\s+checkout\s+\.",           # git checkout .
    r"rm\s+-rf\s+\.",                 # rm -rf .
    r":\s*>\s*/dev/",                 # redirect to /dev/ devices
    r"dd\s+if=",                      # dd block writes
    r"mkfs\.",                        # filesystem formatting
]

_TRANSIENT_PATTERNS = ["temporary", "rate limit", "transient", "try again"]
_PATH_OUTSIDE_PATTERNS = [
    "outside the project",
    "outside project",
    "not in allowed",
    "path not allowed",
    "additionaldirectories",
]
_REPORT_WRITE_PATTERNS = [
    r"\.claude[/\\]data[/\\]",
    # The data directory's own folder name, taken from the one spelling (aiteam.paths).
    r"[/\\]" + re.escape(Path(DEFAULT_DATA_DIR).name) + r"[/\\]",
    r"reports?[/\\]\d",
]


def _matches_any_str(text: str, patterns: list[str]) -> bool:
    text_lower = text.lower()
    return any(p in text_lower for p in patterns)


def _matches_any_re(text: str, patterns: list[str]) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def classify(tool_name: str, tool_input: dict, reason: str) -> tuple[DenialCategory, str, str]:
    """Classify a permission denial into one of 4 action categories.

    Returns (category, hint, additional_context).
    """
    # Transient / rate-limit → retry once
    if _matches_any_str(reason, _TRANSIENT_PATTERNS):
        return (
            "recoverable_with_retry",
            "This looks like a transient denial — retrying automatically.",
            "",
        )

    # Write to .claude/data/... or report paths → use report_save instead
    if tool_name in ("Write", "Edit"):
        file_path = tool_input.get("file_path", tool_input.get("path", ""))
        if _matches_any_re(file_path, _REPORT_WRITE_PATTERNS):
            return (
                "recoverable_with_workaround",
                "Use the report_save MCP tool instead of writing directly to the OS data directory or report paths.",
                (
                    "Direct writes to OS data/report directories are blocked. "
                    "Call report_save(author=..., topic=..., content=..., report_type=...) to save reports."
                ),
            )

    # Bash dangerous commands → needs user approval
    if tool_name == "Bash":
        command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
        if _matches_any_re(command, _DANGEROUS_BASH_PATTERNS):
            return (
                "needs_user_approval",
                "This command requires explicit user approval. Create a briefing to request it.",
                (
                    f"Dangerous Bash command blocked: {reason}. "
                    "Do NOT retry. If this action is necessary, create a briefing for the user."
                ),
            )
        # Non-dangerous Bash denial
        return (
            "needs_user_approval",
            "Bash command was denied. Consider a safer alternative or request user approval.",
            f"Bash denied: {reason}.",
        )

    # Path outside project → needs user approval
    if _matches_any_str(reason, _PATH_OUTSIDE_PATTERNS):
        return (
            "needs_user_approval",
            "Path is outside allowed project directories. Request user to add it to additionalDirectories.",
            (
                "Access denied: path is outside the project root. "
                "Leader has been notified. Ask the user to extend additionalDirectories if access is needed."
            ),
        )

    # Unknown / unclassified
    return (
        "permanent_denial",
        "",
        f"Permission denied with no known recovery path: {reason}",
    )


# Calls already tried again, by the id the host gives each call. A file, so that a restart
# does not try one twice, and the hook of a session from before this module shares it
# (aiteam.hooks.permission_denied_recovery).
_RETRIED_FILE = "permission_denied_retry.json"
_FORGET_AFTER_S = 3600
_retried_lock = threading.Lock()


def try_again(call_id: str, tool_name: str, tool_input: dict, reason: str) -> bool:
    """Whether the model may repeat this refused call: a passing refusal, once per call. Blocking."""
    if classify(tool_name, tool_input, reason)[0] != "recoverable_with_retry" or not call_id:
        return False
    path = os_data_dir() / _RETRIED_FILE
    with _retried_lock:
        now = time.time()
        retried = {key: entry for key, entry in _retried(path).items() if now - entry.get("ts", 0) < _FORGET_AFTER_S}
        if call_id in retried:
            return False
        retried[call_id] = {"ts": now, "retried": True}
        path.write_text(json.dumps(retried), encoding="utf-8")
    return True


def _retried(path: Path) -> dict[str, dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.warning("%s was not readable; starting over", path)
        return {}
